// Copyright (C) 2026 Percona LLC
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

// Package explain fills fixed templates from the record (spec 7.8): a cause from a fixed list, evidence,
// a confidence and, unless unclear, a text-only suggestion. EXPLAIN is never run.
package explain

import (
	"fmt"
	"math"
	"sort"

	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

// Cause is exported as a metric label, so it comes from this fixed list.
type Cause string

// Causes.
const (
	LockContention  Cause = "lock_contention"
	ConnectionStorm Cause = "connection_storm"
	DiskSaturation  Cause = "disk_saturation"
	SlowDiskWrites  Cause = "slow_disk_writes"
	PlanRegression  Cause = "plan_regression"
	ReplicationLag  Cause = "replication_lag"
	MemoryPressure  Cause = "memory_pressure"
	Unknown         Cause = "unknown"
)

// Confidence of an explanation.
type Confidence string

// Confidences.
const (
	Clear   Confidence = "clear"
	Likely  Confidence = "likely"
	Unclear Confidence = "unclear"
)

const (
	maxDigests        = 10
	maxQueries        = 10
	maxWaiterQueries  = 3
	clearLockSeconds  = 10
	connectionsShare  = 0.8
	abortedPerSecond  = 10.0
	diskClear         = 0.9
	diskLikely        = 0.7
	diskWriteSlowX    = 4.0
	diskWriteSlowMs   = 2.0
	diskWriteMinMs    = 0.1
	diskWriteClearN   = 2
	digestShareClear  = 0.5
	digestShareLikely = 0.25
	lagClearS         = 60.0
	memClear          = 0.05
	memLikely         = 0.10
)

// Role of a statement in an incident's evidence; it is exported as a metric label, so it comes from this fixed list.
type Role string

// Roles.
const (
	Blocker Role = "blocker"
	Waiter  Role = "waiter"
	Top     Role = "top"
)

// IdleInTransaction is the text of the blocker row when the blocker was idle and none of its statements was read;
// that row has an empty digest.
const IdleInTransaction = "idle in transaction"

// Query is one statement named as evidence: its digest and normalized digest text, never session details.
// Seconds is the statement time in the window for Top, and the longest wait for Waiter. For Blocker it is how long
// the blocking transaction was known to be open: the longest of its age, its statement's run time and the span the
// lock waits were seen. The Blocker row names the statement the blocker was running, else the last statement of its
// open transaction, else it has no digest and the text IdleInTransaction.
type Query struct {
	Role    Role
	Digest  string
	Text    string
	Seconds float64
}

// Explanation is what the record says about one incident; BlockingSessions are for the local command only.
// Queries holds at most 10 statements: the blocker, up to 3 waiter digests, then the top digests.
type Explanation struct {
	Cause            Cause
	Confidence       Confidence
	Evidence         []string
	Suggestion       string
	Digests          []string
	Queries          []Query
	BlockingSessions []uint64
}

var causes = map[scrape.Kind]Cause{
	scrape.Locks: LockContention, scrape.Connections: ConnectionStorm, scrape.Disk: DiskSaturation,
	scrape.QueryPlan: PlanRegression, scrape.Replication: ReplicationLag, scrape.Memory: MemoryPressure,
}

// Baseline holds the normals an explanation compares the record with; a field is nil when unknown.
type Baseline struct {
	DiskWriteMs *float64
}

// Explain explains an incident of the given type from the samples of its window and the service's normals.
func Explain(kind scrape.Kind, samples []sample.Sample, base Baseline) Explanation {
	cause, ok := causes[kind]
	if !ok {
		cause = Unknown
	}
	digests := topDigests(samples)
	e := Explanation{Cause: cause, Confidence: Unclear}
	for _, d := range digests {
		e.Digests = append(e.Digests, d.digest)
	}
	switch cause {
	case LockContention:
		explainLocks(&e, samples)
	case ConnectionStorm:
		explainConnections(&e, samples)
	case DiskSaturation:
		explainDisk(&e, samples, base)
	case PlanRegression:
		explainPlan(&e, digests)
	case ReplicationLag:
		explainReplication(&e, samples)
	case MemoryPressure:
		explainMemory(&e, samples)
	default:
		explainUnknown(&e, samples, digests)
	}
	for _, d := range digests[:min(len(digests), max(0, maxQueries-len(e.Queries)))] {
		e.Queries = append(e.Queries, Query{Role: Top, Digest: d.digest, Text: d.text, Seconds: d.seconds})
	}
	if e.Confidence != Unclear {
		e.Suggestion = suggestions[e.Cause]
	}
	return e
}

type digestTotal struct {
	digest, text string
	seconds      float64
	count        int64
}

func topDigests(samples []sample.Sample) []digestTotal {
	byDigest := make(map[string]*digestTotal)
	for _, s := range samples {
		st := sampler.Of(s)
		if st == nil {
			continue
		}
		for _, d := range st.Digests {
			if d.SecondsDelta == nil || d.CountDelta == nil {
				continue
			}
			t, ok := byDigest[d.Digest]
			if !ok {
				t = &digestTotal{digest: d.Digest, text: d.Text}
				byDigest[d.Digest] = t
			}
			t.seconds += *d.SecondsDelta
			t.count += *d.CountDelta
		}
	}
	out := make([]digestTotal, 0, len(byDigest))
	for _, t := range byDigest {
		if t.seconds > 0 {
			out = append(out, *t)
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].seconds != out[j].seconds {
			return out[i].seconds > out[j].seconds
		}
		return out[i].digest < out[j].digest
	})
	return out[:min(len(out), maxDigests)]
}

type blocker struct {
	seen, maxWaiters int
	session          *sampler.Session
	read             *sampler.Blocker
	maxTimeS         int64
	first, last      float64
}

// findBlocker returns the thread that kept the most sessions waiting the longest, and what was seen of it.
func findBlocker(samples []sample.Sample) (int64, *blocker) {
	blockers := make(map[int64]*blocker)
	for _, s := range samples {
		st := sampler.Of(s)
		if st == nil {
			continue
		}
		for thread, w := range waitersOf(s) {
			b, ok := blockers[thread]
			if !ok {
				b = &blocker{first: s.Time}
				blockers[thread] = b
			}
			b.seen++
			b.last = s.Time
			for i := range st.Blockers {
				x := &st.Blockers[i]
				if x.ThreadID != thread {
					continue
				}
				if x.TrxAgeS != nil {
					b.maxTimeS = max(b.maxTimeS, *x.TrxAgeS)
				}
				if x.Digest != "" || b.read == nil || b.read.Digest == "" {
					b.read = x
				}
			}
			b.maxWaiters = max(b.maxWaiters, len(w))
			for i := range st.Sessions {
				if st.Sessions[i].ThreadID == thread {
					b.session = &st.Sessions[i]
					b.maxTimeS = max(b.maxTimeS, st.Sessions[i].TimeS)
				}
			}
		}
	}
	var top *blocker
	var topThread int64
	for thread, b := range blockers {
		if top == nil || b.seen*b.maxWaiters > top.seen*top.maxWaiters || (b.seen*b.maxWaiters == top.seen*top.maxWaiters && thread < topThread) {
			top, topThread = b, thread
		}
	}
	return topThread, top
}

// waitersOf maps each blocking thread of a sample to the set of threads waiting for it.
func waitersOf(s sample.Sample) map[int64]map[int64]bool {
	waiters := make(map[int64]map[int64]bool)
	st := sampler.Of(s)
	if st == nil {
		return waiters
	}
	for _, p := range st.LockPairs {
		if waiters[p.Blocking] == nil {
			waiters[p.Blocking] = make(map[int64]bool)
		}
		waiters[p.Blocking][p.Waiting] = true
	}
	return waiters
}

// waiterQueries returns the digests of the sessions that waited for thread, one per digest, longest wait first.
func waiterQueries(samples []sample.Sample, thread int64) []Query {
	byDigest := make(map[string]*Query)
	for _, s := range samples {
		st := sampler.Of(s)
		if st == nil {
			continue
		}
		waiting := waitersOf(s)[thread]
		for _, x := range st.Sessions {
			if !waiting[x.ThreadID] || x.Digest == "" {
				continue
			}
			q, ok := byDigest[x.Digest]
			if !ok {
				q = &Query{Role: Waiter, Digest: x.Digest, Text: x.DigestText}
				byDigest[x.Digest] = q
			}
			q.Seconds = max(q.Seconds, float64(x.TimeS))
		}
	}
	out := make([]Query, 0, len(byDigest))
	for _, q := range byDigest {
		out = append(out, *q)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Seconds != out[j].Seconds {
			return out[i].Seconds > out[j].Seconds
		}
		return out[i].Digest < out[j].Digest
	})
	return out[:min(len(out), maxWaiterQueries)]
}

func explainLocks(e *Explanation, samples []sample.Sample) {
	thread, top := findBlocker(samples)
	if top == nil {
		e.Evidence = append(e.Evidence, "no row-lock waits were seen in the record")
		return
	}
	e.Evidence = append(e.Evidence, fmt.Sprintf("up to %d sessions waited for one blocking session, seen in %d samples", top.maxWaiters, top.seen))
	e.Evidence = append(e.Evidence, blockerEvidence(top))
	if q, ok := blockerQuery(top); ok {
		e.Queries = append(e.Queries, q)
	}
	e.Queries = append(e.Queries, waiterQueries(samples, thread)...)
	if top.session != nil && top.session.ID > 0 {
		e.BlockingSessions = []uint64{uint64(top.session.ID)}
	}
	e.Confidence = Likely
	if top.seen >= clearLockSeconds && top.maxWaiters >= 2 {
		e.Confidence = Clear
	}
}

func blockerEvidence(top *blocker) string {
	switch {
	case top.session != nil && top.session.DigestText != "":
		return "the blocking session was running: " + top.session.DigestText
	case top.read != nil && top.read.DigestText != "":
		return "the blocking session was idle in an open transaction; its last statement: " + top.read.DigestText
	default:
		return "the blocking session was idle, holding an open transaction"
	}
}

// blockerQuery names the blocker's statement; a blocker seen running a statement without a digest is not named.
func blockerQuery(top *blocker) (Query, bool) {
	seconds := max(float64(top.maxTimeS), top.last-top.first)
	switch {
	case top.session != nil && top.session.Digest != "":
		return Query{Role: Blocker, Digest: top.session.Digest, Text: top.session.DigestText, Seconds: seconds}, true
	case top.session != nil:
		return Query{}, false
	case top.read != nil && top.read.Digest != "":
		return Query{Role: Blocker, Digest: top.read.Digest, Text: top.read.DigestText, Seconds: seconds}, true
	default:
		return Query{Role: Blocker, Text: IdleInTransaction, Seconds: seconds}, true
	}
}

func explainConnections(e *Explanation, samples []sample.Sample) {
	peak, limit, first, aborted := 0.0, 0, math.NaN(), 0.0
	for _, s := range samples {
		st := sampler.Of(s)
		c, ok := 0.0, false
		if st != nil {
			c, ok = st.Status["Threads_connected"]
		}
		if ok {
			peak = max(peak, c)
			if math.IsNaN(first) {
				first = c
			}
		}
		limit = max(limit, s.MaxConnections)
		if st == nil {
			continue
		}
		r := st.Rates["Aborted_connects"]
		if r != nil {
			aborted = max(aborted, *r)
		}
	}
	e.Evidence = append(e.Evidence, fmt.Sprintf("connected threads peaked at %.0f of %d allowed", peak, limit),
		fmt.Sprintf("failed connection attempts peaked at %.0f per second", aborted))
	switch {
	case limit > 0 && peak > connectionsShare*float64(limit):
		e.Confidence = Clear
	case aborted > abortedPerSecond, !math.IsNaN(first) && first > 0 && peak >= 2*first:
		e.Confidence = Likely
	}
}

// explainDisk prefers slow writes, against their normal, to busy time: a busy disk is often only a loaded one.
func explainDisk(e *Explanation, samples []sample.Sample, base Baseline) {
	peak, slow, slowPeak := -1.0, 0, 0.0
	for _, s := range samples {
		if s.Host == nil {
			continue
		}
		if s.Host.DiskBusy != nil {
			peak = max(peak, *s.Host.DiskBusy)
		}
		ms := s.Host.DiskWriteLatencyMs
		if slowWrite(ms, base.DiskWriteMs) {
			slow++
			slowPeak = max(slowPeak, *ms)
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
	e.Evidence = append(e.Evidence, fmt.Sprintf("disk busy peaked at %.0f%%", 100*peak))
	switch {
	case peak > diskClear:
		e.Confidence = Clear
	case peak > diskLikely:
		e.Confidence = Likely
	}
}

// slowWrite reports whether writes took at least 4 times their normal, floored at 0.1 ms, and at least 2 ms.
func slowWrite(ms, normalMs *float64) bool {
	return ms != nil && normalMs != nil && *ms >= diskWriteSlowMs && *ms >= diskWriteSlowX*max(*normalMs, diskWriteMinMs)
}

func explainSlowWrites(e *Explanation, slow int, peakMs, normalMs, busy float64) {
	e.Cause = SlowDiskWrites
	e.Evidence = append(e.Evidence, fmt.Sprintf("disk writes took %.1f ms at peak against a normal of %.1f ms; "+
		"commits wait on fsync", peakMs, normalMs))
	if busy >= 0 {
		e.Evidence = append(e.Evidence, fmt.Sprintf("disk busy peaked at %.0f%%", 100*busy))
	}
	e.Confidence = Likely
	if slow >= diskWriteClearN {
		e.Confidence = Clear
	}
}

func explainPlan(e *Explanation, digests []digestTotal) {
	total := 0.0
	for _, d := range digests {
		total += d.seconds
	}
	if total == 0 {
		e.Evidence = append(e.Evidence, "no statement took database time in the record")
		return
	}
	top := digests[0]
	share := top.seconds / total
	e.Evidence = append(e.Evidence, fmt.Sprintf("one statement took %.0f%% of the statement time: %s", 100*share, top.text))
	if top.count > 0 {
		e.Evidence = append(e.Evidence, fmt.Sprintf("it ran %d times, %.3f s each on average", top.count, top.seconds/float64(top.count)))
	}
	switch {
	case share > digestShareClear:
		e.Confidence = Clear
	case share > digestShareLikely:
		e.Confidence = Likely
	}
}

func explainReplication(e *Explanation, samples []sample.Sample) {
	stopped, firstLag, lastLag := false, math.NaN(), math.NaN()
	for _, s := range samples {
		st := sampler.Of(s)
		if st == nil || st.Replication == nil {
			continue
		}
		r := st.Replication
		stopped = stopped || r.IORunning != "Yes" || r.SQLRunning != "Yes"
		if r.LagSeconds != nil {
			if math.IsNaN(firstLag) {
				firstLag = *r.LagSeconds
			}
			lastLag = *r.LagSeconds
		}
	}
	switch {
	case stopped:
		e.Evidence = append(e.Evidence, "a replication thread stopped")
		e.Confidence = Clear
	case !math.IsNaN(lastLag):
		e.Evidence = append(e.Evidence, fmt.Sprintf("replica lag went from %.0f s to %.0f s", firstLag, lastLag))
		if lastLag > lagClearS {
			e.Confidence = Clear
		} else if lastLag > firstLag {
			e.Confidence = Likely
		}
	default:
		e.Evidence = append(e.Evidence, "no replica status in the record")
	}
}

func explainMemory(e *Explanation, samples []sample.Sample) {
	low, swap := math.Inf(1), 0.0
	for _, s := range samples {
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
	e.Evidence = append(e.Evidence, fmt.Sprintf("available memory fell to %.1f%% of the host", 100*low))
	if swap > 0 {
		e.Evidence = append(e.Evidence, fmt.Sprintf("swap in use: %.0f MiB", swap/(1<<20)))
	}
	switch {
	case low < memClear:
		e.Confidence = Clear
	case low < memLikely:
		e.Confidence = Likely
	}
}

func explainUnknown(e *Explanation, samples []sample.Sample, digests []digestTotal) {
	peak := 0.0
	for _, s := range samples {
		st := sampler.Of(s)
		if st != nil {
			peak = max(peak, st.Status["Threads_running"])
		}
	}
	e.Evidence = append(e.Evidence, fmt.Sprintf("running threads peaked at %.0f", peak))
	if len(digests) > 0 {
		e.Evidence = append(e.Evidence, "the statement with the most time: "+digests[0].text)
	}
}
