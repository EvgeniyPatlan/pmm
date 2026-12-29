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
	"sort"
	"strings"

	"github.com/percona/pmm/agent/agents/atc/explain"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// blocker is what the window's lock waits show of one blocking session.
type blocker struct {
	pid         int32
	rows        int
	maxWaiters  int
	waiters     map[int32]bool
	queryID     string
	state       string
	ageS        float64
	first, last float64
}

// idle reports a blocker last seen idle in an open transaction.
func (b *blocker) idle() bool {
	return strings.HasPrefix(b.state, "idle in transaction")
}

// heldS is how long the blocker was known to hold its transaction: its age, or the span its lock waits were seen.
func (b *blocker) heldS() float64 {
	return max(b.ageS, b.last-b.first)
}

// findBlocker returns the blocking session named in the most lock wait rows of the window, nil when there are none.
func findBlocker(window []sample.Sample) *blocker {
	byPID := make(map[int32]*blocker)
	for _, s := range window {
		inSample := make(map[int32]int)
		for _, w := range readings(s).Waits {
			b, ok := byPID[w.BlockingPID]
			if !ok {
				b = &blocker{pid: w.BlockingPID, waiters: make(map[int32]bool), first: s.Time}
				byPID[w.BlockingPID] = b
			}
			b.rows++
			b.waiters[w.WaitingPID] = true
			b.last, b.state = s.Time, w.BlockingState
			if w.BlockingQueryID != "" {
				b.queryID = w.BlockingQueryID
			}
			if w.BlockingXactAgeS != nil {
				b.ageS = max(b.ageS, *w.BlockingXactAgeS)
			}
			inSample[w.BlockingPID]++
			b.maxWaiters = max(b.maxWaiters, inSample[w.BlockingPID])
		}
	}
	var top *blocker
	for _, b := range byPID {
		if top == nil || b.rows > top.rows || (b.rows == top.rows && b.pid < top.pid) {
			top = b
		}
	}
	return top
}

func explainLocks(e *explain.Explanation, window []sample.Sample) {
	top := findBlocker(window)
	if top == nil {
		e.Evidence = append(e.Evidence, "no lock waits were seen in the record")
		return
	}
	texts := statementTexts(window)
	waiters, longest := waiterQueries(window, top.pid, texts)
	e.Evidence = append(e.Evidence, waitersEvidence(len(top.waiters)), blockerEvidence(top, texts[top.queryID]))
	if longest >= 0 {
		e.Evidence = append(e.Evidence, fmt.Sprintf("the longest wait was up to %.0f s", longest))
	}
	q, ok := blockerQuery(top, texts[top.queryID])
	if ok {
		e.Queries = append(e.Queries, q)
	}
	e.Queries = append(e.Queries, waiters...)
	if top.pid > 0 {
		e.BlockingSessions = []uint64{uint64(top.pid)}
	}
	e.Confidence = explain.Likely
	if top.maxWaiters >= 2 && top.heldS() >= clearLockSeconds {
		e.Confidence = explain.Clear
	}
}

func waitersEvidence(n int) string {
	if n == 1 {
		return "1 session waited on locks held by one session"
	}
	return fmt.Sprintf("%d sessions waited on locks held by one session", n)
}

func blockerEvidence(top *blocker, text string) string {
	switch {
	case top.idle() && text != "":
		return "the blocking session was idle in an open transaction; its last statement: " + text
	case top.idle():
		return "the blocking session was idle, holding an open transaction"
	case text != "":
		return "the blocking session was running: " + text
	default:
		return "the blocking session was running a statement with no query id"
	}
}

// blockerQuery names the blocker's statement; a blocker without a query id is named only when idle in transaction.
func blockerQuery(top *blocker, text string) (explain.Query, bool) {
	seconds := top.heldS()
	switch {
	case top.queryID != "":
		return explain.Query{Role: explain.Blocker, Digest: top.queryID, Text: text, Seconds: seconds}, true
	case top.idle():
		return explain.Query{Role: explain.Blocker, Text: explain.IdleInTransaction, Seconds: seconds}, true
	default:
		return explain.Query{}, false
	}
}

// waiterQueries returns the query ids that waited on pid, one row each, longest wait first, and the longest wait
// (an upper bound, the waiting statement's age), -1 when unknown.
func waiterQueries(window []sample.Sample, pid int32, texts map[string]string) ([]explain.Query, float64) {
	byID := make(map[string]*explain.Query)
	longest := -1.0
	for _, s := range window {
		for _, w := range readings(s).Waits {
			if w.BlockingPID != pid {
				continue
			}
			wait := -1.0
			if w.WaitS != nil {
				wait = *w.WaitS
				longest = max(longest, wait)
			}
			if w.WaitingQueryID == "" {
				continue
			}
			q, ok := byID[w.WaitingQueryID]
			if !ok {
				q = &explain.Query{Role: explain.Waiter, Digest: w.WaitingQueryID, Text: texts[w.WaitingQueryID]}
				byID[w.WaitingQueryID] = q
			}
			q.Seconds = max(q.Seconds, wait)
		}
	}
	out := make([]explain.Query, 0, len(byID))
	for _, q := range byID {
		out = append(out, *q)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Seconds != out[j].Seconds {
			return out[i].Seconds > out[j].Seconds
		}
		return out[i].Digest < out[j].Digest
	})
	return out[:min(len(out), maxWaiterQueries)], longest
}
