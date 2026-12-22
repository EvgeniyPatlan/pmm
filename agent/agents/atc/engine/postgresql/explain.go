// Copyright (C) 2023 Percona LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//  http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package postgresql

import (
	"fmt"
	"math"
	"sort"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/explain"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

var causes = map[scrape.Kind]explain.Cause{
	scrape.Locks: explain.LockContention, scrape.Connections: explain.ConnectionStorm,
	scrape.LongTransaction: explain.LongTransaction, scrape.Disk: explain.DiskSaturation,
	scrape.QueryPlan: explain.PlanRegression, scrape.Replication: explain.ReplicationLag, scrape.Memory: explain.MemoryPressure,
}

// suggestions are the fixed PostgreSQL suggestion texts, one per cause; "unclear" explanations carry none.
var suggestions = map[explain.Cause]string{
	explain.LockContention: "Find the blocking transaction in the blocker row and end it in the application, " +
		"or set idle_in_transaction_session_timeout.",
	explain.ConnectionStorm: "Client connections came close to max_connections. Check the application's pool size " +
		"and retry behaviour, or raise max_connections if the load is expected.",
	explain.LongTransaction: "Long open transactions hold locks and stop vacuum from removing dead rows; commit or roll back " +
		"in the application, and consider idle_in_transaction_session_timeout.",
	explain.TempFiles: "Statements are sorting or hashing on disk; check work_mem for the top statements.",
	explain.DiskSaturation: "The disk was nearly always busy. Look for large sequential scans or sorts among the statements " +
		"below and check the disk's throughput.",
	explain.SlowDiskWrites: "Disk writes were slow, so commits waited on the WAL fsync. Check the storage and other I/O on the host.",
	explain.PlanRegression: "One statement took most of the database time. Run EXPLAIN on it by hand and look " +
		"for a sequential scan, a changed plan or a missing index.",
	explain.ReplicationLag: "The standby fell behind or stopped replaying WAL. Check the WAL receiver and the standby's " +
		"log for errors, and the primary's write rate.",
	explain.MemoryPressure: "The host ran low on available memory. Check shared_buffers, work_mem times the number " +
		"of active sessions, and other processes on the host.",
}

// Confidence thresholds, as MySQL's.
const (
	maxDigests        = 10
	maxQueries        = 10
	maxWaiterQueries  = 3
	clearLockSeconds  = 10.0
	diskClear         = 0.9
	diskLikely        = 0.7
	diskWriteClearN   = 2
	digestShareClear  = 0.5
	digestShareLikely = 0.25
	memClear          = 0.05
	memLikely         = 0.10
	tempFilesClearX   = 4.0
	tempFilesLikelyX  = 2.0
)

// Explain explains an incident of the given type from the samples of its window and the service's normals.
func Explain(kind scrape.Kind, window []sample.Sample, base explain.Baseline) explain.Explanation {
	cause, ok := causes[kind]
	if !ok {
		cause = explain.Unknown
	}
	stmts := topStatements(window)
	e := explain.Explanation{Cause: cause, Confidence: explain.Unclear}
	for _, st := range stmts {
		e.Digests = append(e.Digests, st.id)
	}
	switch cause {
	case explain.LockContention:
		explainLocks(&e, window)
	case explain.ConnectionStorm:
		explainConnections(&e, window)
	case explain.LongTransaction:
		explainLongTransaction(&e, window)
	case explain.DiskSaturation:
		explainDisk(&e, window, base, stmts)
	case explain.PlanRegression:
		explainPlan(&e, window, stmts)
	case explain.ReplicationLag:
		explainReplication(&e, window)
	case explain.MemoryPressure:
		explainMemory(&e, window)
	default:
		explainUnknown(&e, window, stmts)
	}
	for _, st := range stmts[:min(len(stmts), max(0, maxQueries-len(e.Queries)))] {
		e.Queries = append(e.Queries, explain.Query{Role: explain.Top, Digest: st.id, Text: st.text, Seconds: st.seconds})
	}
	if e.Confidence != explain.Unclear {
		e.Suggestion = suggestions[e.Cause]
	}
	return e
}

type statementTotal struct {
	id, text string
	seconds  float64
	calls    int64
}

// topStatements sums each query id's statement time and calls over the window, most time first.
func topStatements(window []sample.Sample) []statementTotal {
	byID := make(map[string]*statementTotal)
	for _, s := range window {
		for _, st := range readings(s).Statements {
			if st.SecondsDelta == nil || st.CallsDelta == nil {
				continue
			}
			t, ok := byID[st.QueryID]
			if !ok {
				t = &statementTotal{id: st.QueryID, text: st.Text}
				byID[st.QueryID] = t
			}
			t.seconds += *st.SecondsDelta
			t.calls += *st.CallsDelta
		}
	}
	out := make([]statementTotal, 0, len(byID))
	for _, t := range byID {
		if t.seconds > 0 {
			out = append(out, *t)
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].seconds != out[j].seconds {
			return out[i].seconds > out[j].seconds
		}
		return out[i].id < out[j].id
	})
	return out[:min(len(out), maxDigests)]
}

// statementTexts maps each query id read from pg_stat_statements in the window to its normalized text.
func statementTexts(window []sample.Sample) map[string]string {
	texts := make(map[string]string)
	for _, s := range window {
		for _, st := range readings(s).Statements {
			if st.Text != "" {
				texts[st.QueryID] = st.Text
			}
		}
	}
	return texts
}

func explainConnections(e *explain.Explanation, window []sample.Sample) {
	peak, peakTotal, usable, first, full := 0, 0, 0, -1, false
	for _, s := range window {
		db := readings(s)
		a := db.Activity
		if a == nil {
			continue
		}
		if first < 0 {
			first = a.Total
		}
		peak, peakTotal = max(peak, a.ClientBackends), max(peakTotal, a.Total)
		if db.Settings != nil {
			usable = max(usable, db.Settings.MaxConnections-db.Settings.Reserved)
		}
		full = full || connectionsFull(db)
	}
	if first < 0 {
		e.Evidence = append(e.Evidence, "no connection count in the record")
		return
	}
	e.Evidence = append(e.Evidence,
		fmt.Sprintf("client connections peaked at %d of the %d that max_connections leaves to clients", peak, usable),
		fmt.Sprintf("application connections went from %d to %d at peak", first, peakTotal))
	switch {
	case full:
		e.Confidence = explain.Clear
	case first > 0 && float64(peakTotal) >= connectionsRatio*float64(first):
		e.Confidence = explain.Likely
	}
}

// explainLongTransaction is clear when the latest activity reading shows the long transaction, likely when any did.
func explainLongTransaction(e *explain.Explanation, window []sample.Sample) {
	oldest, idle, seen, latest := -1.0, 0, false, false
	for _, s := range window {
		a := readings(s).Activity
		if a == nil {
			continue
		}
		if a.OldestXactAgeS != nil {
			oldest = max(oldest, *a.OldestXactAgeS)
		}
		idle = max(idle, a.IdleInXact)
		latest = longTransaction(a)
		seen = seen || latest
	}
	if oldest < 0 {
		e.Evidence = append(e.Evidence, "no open transaction was seen in the record")
		return
	}
	e.Evidence = append(e.Evidence, fmt.Sprintf("oldest transaction open %.0f s, %d sessions idle in transaction", oldest, idle))
	switch {
	case latest:
		e.Confidence = explain.Clear
	case seen:
		e.Confidence = explain.Likely
	}
}

// explainDisk names temporary files when they rose, then slow writes against their normal, then busy time.
func explainDisk(e *explain.Explanation, window []sample.Sample, base explain.Baseline, stmts []statementTotal) {
	if explainTempFiles(e, window, stmts) {
		return
	}
	peak, slow, slowPeak := -1.0, 0, 0.0
	for _, s := range window {
		if s.Host == nil {
			continue
		}
		if s.Host.DiskBusy != nil {
			peak = max(peak, *s.Host.DiskBusy)
		}
		if (detect.DiskWrite{Ms: s.Host.DiskWriteLatencyMs, NormalMs: base.DiskWriteMs}).Slow() {
			slow++
			slowPeak = max(slowPeak, *s.Host.DiskWriteLatencyMs)
		}
	}
	if slow > 0 {
		explainSlowWrites(e, slow, slowPeak, *base.DiskWriteMs, peak)
		return
	}
	if peak < 0 {
		e.Evidence = append(e.Evidence, "no disk reading in the record")
		return
	}
	e.Evidence = append(e.Evidence, fmt.Sprintf("disk busy peaked at %.0f%%", percent*peak))
	switch {
	case peak > diskClear:
		e.Confidence = explain.Clear
	case peak > diskLikely:
		e.Confidence = explain.Likely
	}
}

func explainSlowWrites(e *explain.Explanation, slow int, peakMs, normalMs, busy float64) {
	e.Cause = explain.SlowDiskWrites
	e.Evidence = append(e.Evidence, fmt.Sprintf("disk writes took %.1f ms at peak against a normal of %.1f ms; "+
		"commits wait on fsync", peakMs, normalMs))
	if busy >= 0 {
		e.Evidence = append(e.Evidence, fmt.Sprintf("disk busy peaked at %.0f%%", percent*busy))
	}
	e.Confidence = explain.Likely
	if slow >= diskWriteClearN {
		e.Confidence = explain.Clear
	}
}

// explainTempFiles reports temporary files rising over the window's first rate, which stands for their normal.
func explainTempFiles(e *explain.Explanation, window []sample.Sample, stmts []statementTotal) bool {
	var normal *float64
	peak := 0.0
	for _, s := range window {
		r := readings(s).Rates["temp_files"]
		if r == nil {
			continue
		}
		if normal == nil {
			normal = r
		}
		peak = max(peak, *r)
	}
	if normal == nil {
		return false
	}
	rise := (peak + eps) / (*normal + eps)
	if rise < tempFilesLikelyX {
		return false
	}
	e.Cause = explain.TempFiles
	e.Evidence = append(e.Evidence, fmt.Sprintf("%.1f temporary files per second, normal %.1f", peak, *normal))
	if len(stmts) > 0 {
		e.Evidence = append(e.Evidence, "the statement with the most time: "+stmts[0].text)
	}
	e.Confidence = explain.Likely
	if rise >= tempFilesClearX {
		e.Confidence = explain.Clear
	}
	return true
}

// explainPlan rates the top statement's share of the statement time; tuples per transaction are evidence only.
func explainPlan(e *explain.Explanation, window []sample.Sample, stmts []statementTotal) {
	peak := -1.0
	for _, s := range window {
		perXact, ok := tuplesPerXact(values(s))
		if ok {
			peak = max(peak, perXact)
		}
	}
	total := 0.0
	for _, st := range stmts {
		total += st.seconds
	}
	share := 0.0
	if total == 0 {
		e.Evidence = append(e.Evidence, "no statement took database time in the record")
	} else {
		top := stmts[0]
		share = top.seconds / total
		e.Evidence = append(e.Evidence, fmt.Sprintf("one statement took %.0f%% of the statement time: %s", percent*share, top.text))
		if top.calls > 0 {
			e.Evidence = append(e.Evidence, fmt.Sprintf("it ran %d times, %.3f s each on average", top.calls, top.seconds/float64(top.calls)))
		}
	}
	if peak >= 0 {
		e.Evidence = append(e.Evidence, fmt.Sprintf("tuples returned per transaction peaked at %.0f, a sign of sequential scans", peak))
	}
	switch {
	case share > digestShareClear:
		e.Confidence = explain.Clear
	case share > digestShareLikely:
		e.Confidence = explain.Likely
	}
}

func explainReplication(e *explain.Explanation, window []sample.Sample) {
	stopped, firstLag, lastLag, delay := false, math.NaN(), math.NaN(), 0.0
	for _, s := range window {
		r := readings(s).Replication
		if r == nil || !r.InRecovery {
			continue
		}
		stopped = stopped || (r.ReceiverExpected && !r.Streaming)
		if r.LagS != nil {
			delay = r.ApplyDelayS
			if math.IsNaN(firstLag) {
				firstLag = *r.LagS
			}
			lastLag = *r.LagS
		}
	}
	switch {
	case stopped:
		e.Evidence = append(e.Evidence, "the standby was not streaming WAL from the primary")
		e.Confidence = explain.Clear
	case !math.IsNaN(lastLag):
		e.Evidence = append(e.Evidence, fmt.Sprintf("replay lag went from %.0f s to %.0f s", firstLag, lastLag))
		if lastLag-delay > replicaLagS {
			e.Confidence = explain.Clear
		} else if lastLag > firstLag {
			e.Confidence = explain.Likely
		}
	default:
		e.Evidence = append(e.Evidence, "no standby status in the record")
	}
}

func explainMemory(e *explain.Explanation, window []sample.Sample) {
	low, swap := math.Inf(1), 0.0
	for _, s := range window {
		h := s.Host
		if h == nil {
			continue
		}
		if h.MemAvailableBytes != nil && h.MemTotalBytes != nil && *h.MemTotalBytes > 0 {
			low = min(low, *h.MemAvailableBytes / *h.MemTotalBytes)
		}
		if h.SwapUsedBytes != nil {
			swap = max(swap, *h.SwapUsedBytes)
		}
	}
	if math.IsInf(low, 1) {
		e.Evidence = append(e.Evidence, "no memory reading in the record")
		return
	}
	e.Evidence = append(e.Evidence, fmt.Sprintf("available memory fell to %.1f%% of the host", percent*low))
	if swap > 0 {
		e.Evidence = append(e.Evidence, fmt.Sprintf("swap in use: %.0f MiB", swap/mib))
	}
	switch {
	case low < memClear:
		e.Confidence = explain.Clear
	case low < memLikely:
		e.Confidence = explain.Likely
	}
}

func explainUnknown(e *explain.Explanation, window []sample.Sample, stmts []statementTotal) {
	peak := 0
	for _, s := range window {
		a := readings(s).Activity
		if a != nil {
			peak = max(peak, a.Active)
		}
	}
	e.Evidence = append(e.Evidence, fmt.Sprintf("active sessions peaked at %d", peak))
	if len(stmts) > 0 {
		e.Evidence = append(e.Evidence, "the statement with the most time: "+stmts[0].text)
	}
}

// percent scales a fraction to a percentage, and mib is the bytes in a MiB.
const (
	percent = 100
	mib     = 1 << 20
)
