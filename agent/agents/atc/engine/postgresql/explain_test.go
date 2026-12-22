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

package postgresql

import (
	"fmt"
	"reflect"
	"strings"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/sampler"
	"github.com/percona/pmm/agent/agents/atc/explain"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

const (
	updateText = "UPDATE accounts SET balance = balance - $1 WHERE id = $2"
	selectText = "SELECT * FROM orders WHERE customer = $1"
)

// pgWindow is n seconds of a quiet server, each edited by edit.
func pgWindow(n int, edit func(i int, s *sample.Sample)) []sample.Sample {
	out := make([]sample.Sample, 0, n)
	for i := range n {
		s := pg(float64(i), sampler.Activity{Active: 2, Total: 20, ClientBackends: 22})
		edit(i, &s)
		out = append(out, s)
	}
	return out
}

func quiet(int, *sample.Sample) {}

func db(s *sample.Sample) *sampler.Readings { return sampler.Of(*s) }

func stmt(id, text string, seconds float64, calls int64) sampler.Statement {
	return sampler.Statement{QueryID: id, Text: text, SecondsDelta: new(seconds), CallsDelta: new(calls), RowsDelta: new(int64(0))}
}

// blocked has sessions 201 and 202 wait on session 101, which runs statement 42, in every second.
func blocked(i int, s *sample.Sample) {
	db(s).Activity.LockWaiters = 2
	for _, pid := range []int32{201, 202} {
		db(s).Waits = append(db(s).Waits, sampler.Wait{
			WaitingPID: pid, BlockingPID: 101, WaitingQueryID: "43", BlockingQueryID: "42", BlockingState: "active",
			WaitS: new(float64(i)), BlockingXactAgeS: new(float64(i + 3)),
		})
	}
	if i%5 == 0 {
		db(s).Statements = []sampler.Statement{stmt("42", updateText, 1, 10), stmt("43", selectText, 0.5, 10)}
	}
}

// idleBlocker has session 301 wait on session 102, idle in transaction with no query id, in the last 5 seconds.
func idleBlocker(i int, s *sample.Sample) {
	if i < 15 {
		return
	}
	db(s).Activity.LockWaiters = 1
	db(s).Waits = []sampler.Wait{{WaitingPID: 301, BlockingPID: 102, WaitingQueryID: "43", BlockingState: "idle in transaction"}}
}

func setRate(s *sample.Sample, key string, v float64) { db(s).Rates[key] = new(v) }

func TestExplain(t *testing.T) {
	for _, tc := range []struct {
		name       string
		kind       scrape.Kind
		edit       func(i int, s *sample.Sample)
		base       explain.Baseline
		cause      explain.Cause
		confidence explain.Confidence
		evidence   string
	}{
		{
			name: "locks", kind: scrape.Locks, edit: blocked,
			cause: explain.LockContention, confidence: explain.Clear,
			evidence: "2 sessions waited on locks held by one session",
		},
		{
			name: "locks idle blocker", kind: scrape.Locks, edit: idleBlocker,
			cause: explain.LockContention, confidence: explain.Likely,
			evidence: "1 session waited on locks held by one session",
		},
		{
			name: "connections", kind: scrape.Connections,
			edit:  func(_ int, s *sample.Sample) { db(s).Activity.ClientBackends = 90 },
			cause: explain.ConnectionStorm, confidence: explain.Clear,
			evidence: "client connections peaked at 90 of the 97 that max_connections leaves to clients",
		},
		{
			name: "connections doubled", kind: scrape.Connections,
			edit: func(i int, s *sample.Sample) {
				if i >= 16 {
					db(s).Activity.Total, db(s).Activity.ClientBackends = 45, 47
				}
			},
			cause: explain.ConnectionStorm, confidence: explain.Likely,
			evidence: "client connections peaked at 47 of the 97 that max_connections leaves to clients",
		},
		{
			name: "long transaction", kind: scrape.LongTransaction,
			edit: func(i int, s *sample.Sample) {
				db(s).Activity.IdleInXact = 2
				db(s).Activity.OldestXactAgeS = new(float64(400 + i))
			},
			cause: explain.LongTransaction, confidence: explain.Clear,
			evidence: "oldest transaction open 419 s, 2 sessions idle in transaction",
		},
		{
			name: "temp files", kind: scrape.Disk,
			edit: func(i int, s *sample.Sample) {
				setRate(s, "temp_files", 0.5)
				if i >= 14 {
					setRate(s, "temp_files", 12)
				}
				if i == 15 {
					db(s).Statements = []sampler.Statement{stmt("44", selectText, 3, 2)}
				}
			},
			cause: explain.TempFiles, confidence: explain.Clear,
			evidence: "12.0 temporary files per second, normal 0.5",
		},
		{
			name: "temp files doubled", kind: scrape.Disk,
			edit: func(i int, s *sample.Sample) {
				setRate(s, "temp_files", 2)
				if i == 19 {
					setRate(s, "temp_files", 5)
				}
			},
			cause: explain.TempFiles, confidence: explain.Likely,
			evidence: "5.0 temporary files per second, normal 2.0",
		},
		{
			name: "disk saturation", kind: scrape.Disk,
			edit:  func(_ int, s *sample.Sample) { s.Host = &sample.Host{DiskBusy: new(0.95)} },
			cause: explain.DiskSaturation, confidence: explain.Clear,
			evidence: "disk busy peaked at 95%",
		},
		{
			name: "disk busy", kind: scrape.Disk,
			edit:  func(_ int, s *sample.Sample) { s.Host = &sample.Host{DiskBusy: new(0.8)} },
			cause: explain.DiskSaturation, confidence: explain.Likely,
			evidence: "disk busy peaked at 80%",
		},
		{
			name: "slow disk writes", kind: scrape.Disk, base: explain.Baseline{DiskWriteMs: new(1.0)},
			edit: func(i int, s *sample.Sample) {
				s.Host = &sample.Host{DiskBusy: new(0.5), DiskWriteLatencyMs: new(1.0)}
				if i >= 17 {
					s.Host.DiskWriteLatencyMs = new(9.0)
				}
			},
			cause: explain.SlowDiskWrites, confidence: explain.Clear,
			evidence: "disk writes took 9.0 ms at peak against a normal of 1.0 ms; commits wait on fsync",
		},
		{
			name: "one slow disk write", kind: scrape.Disk, base: explain.Baseline{DiskWriteMs: new(1.0)},
			edit: func(i int, s *sample.Sample) {
				s.Host = &sample.Host{DiskWriteLatencyMs: new(1.0)}
				if i == 19 {
					s.Host.DiskWriteLatencyMs = new(6.0)
				}
			},
			cause: explain.SlowDiskWrites, confidence: explain.Likely,
			evidence: "disk writes took 6.0 ms at peak against a normal of 1.0 ms; commits wait on fsync",
		},
		{
			name: "query plan", kind: scrape.QueryPlan,
			edit: func(i int, s *sample.Sample) {
				setRate(s, "xact", 10)
				setRate(s, "tup_returned", 50000)
				if i%5 == 0 {
					db(s).Statements = []sampler.Statement{stmt("45", selectText, 2, 4), stmt("46", updateText, 0.5, 40)}
				}
			},
			cause: explain.PlanRegression, confidence: explain.Clear,
			evidence: "one statement took 80% of the statement time: " + selectText,
		},
		{
			name: "query plan shared", kind: scrape.QueryPlan,
			edit: func(i int, s *sample.Sample) {
				if i%5 == 0 {
					db(s).Statements = []sampler.Statement{stmt("45", selectText, 2, 4), stmt("46", updateText, 1.5, 40), stmt("47", "SELECT $1", 1.5, 1)}
				}
			},
			cause: explain.PlanRegression, confidence: explain.Likely,
			evidence: "one statement took 40% of the statement time: " + selectText,
		},
		{
			name: "replication", kind: scrape.Replication,
			edit: func(i int, s *sample.Sample) {
				db(s).Replication = &sampler.Replication{InRecovery: true, Streaming: true, LagS: new(float64(10 * i))}
			},
			cause: explain.ReplicationLag, confidence: explain.Clear,
			evidence: "replay lag went from 0 s to 190 s",
		},
		{
			name: "replication stopped", kind: scrape.Replication,
			edit: func(i int, s *sample.Sample) {
				db(s).Replication = &sampler.Replication{InRecovery: true, Streaming: i < 18, ReceiverExpected: true, LagS: new(1.0)}
			},
			cause: explain.ReplicationLag, confidence: explain.Clear,
			evidence: "the standby was not streaming WAL from the primary",
		},
		{
			name: "replication lag rising", kind: scrape.Replication,
			edit: func(i int, s *sample.Sample) {
				db(s).Replication = &sampler.Replication{InRecovery: true, Streaming: true, LagS: new(float64(i))}
			},
			cause: explain.ReplicationLag, confidence: explain.Likely,
			evidence: "replay lag went from 0 s to 19 s",
		},
		{
			name: "memory", kind: scrape.Memory,
			edit: func(_ int, s *sample.Sample) {
				s.Host = &sample.Host{MemAvailableBytes: new(3.0), MemTotalBytes: new(100.0)}
			},
			cause: explain.MemoryPressure, confidence: explain.Clear,
			evidence: "available memory fell to 3.0% of the host",
		},
		{
			name: "memory low", kind: scrape.Memory,
			edit: func(_ int, s *sample.Sample) {
				s.Host = &sample.Host{MemAvailableBytes: new(8.0), MemTotalBytes: new(100.0)}
			},
			cause: explain.MemoryPressure, confidence: explain.Likely,
			evidence: "available memory fell to 8.0% of the host",
		},
		{
			name: "long transaction ended", kind: scrape.LongTransaction,
			edit: func(i int, s *sample.Sample) {
				if i < 10 {
					db(s).Activity.IdleInXact = 1
					db(s).Activity.OldestXactAgeS = new(350.0)
				}
			},
			cause: explain.LongTransaction, confidence: explain.Likely,
			evidence: "oldest transaction open 350 s, 1 sessions idle in transaction",
		},
		{
			name: "unknown", kind: scrape.Unknown, edit: quiet,
			cause: explain.Unknown, confidence: explain.Unclear,
			evidence: "active sessions peaked at 2",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := Explain(tc.kind, pgWindow(20, tc.edit), tc.base)
			assert.Equal(t, tc.cause, e.Cause)
			assert.Equal(t, tc.confidence, e.Confidence)
			require.NotEmpty(t, e.Evidence)
			assert.Equal(t, tc.evidence, e.Evidence[0])
			if tc.confidence == explain.Unclear {
				assert.Empty(t, e.Suggestion)
			} else {
				assert.Equal(t, suggestions[tc.cause], e.Suggestion)
				assert.NotEmpty(t, e.Suggestion)
			}
		})
	}
}

// TestExplainClearAtOpen has the evidence fill only the last 5 s of a 60 s window, as when an incident opens.
func TestExplainClearAtOpen(t *testing.T) {
	for _, tc := range []struct {
		kind  scrape.Kind
		cause explain.Cause
		edit  func(s *sample.Sample)
	}{
		{scrape.Replication, explain.ReplicationLag, func(s *sample.Sample) {
			db(s).Replication = &sampler.Replication{InRecovery: true, ReceiverExpected: true, LagS: new(2.0)}
		}},
		{scrape.Disk, explain.DiskSaturation, func(s *sample.Sample) { s.Host = &sample.Host{DiskBusy: new(0.95)} }},
		{scrape.LongTransaction, explain.LongTransaction, func(s *sample.Sample) {
			db(s).Activity.IdleInXact = 1
			db(s).Activity.OldestXactAgeS = new(400.0)
		}},
		{scrape.Locks, explain.LockContention, func(s *sample.Sample) {
			db(s).Activity.LockWaiters = 2
			for _, pid := range []int32{201, 202} {
				db(s).Waits = append(db(s).Waits, sampler.Wait{
					WaitingPID: pid, BlockingPID: 101, BlockingQueryID: "42", BlockingState: "active", BlockingXactAgeS: new(30.0),
				})
			}
		}},
	} {
		e := Explain(tc.kind, pgWindow(60, func(i int, s *sample.Sample) {
			if i >= 55 {
				tc.edit(s)
			}
		}), explain.Baseline{})
		assert.Equal(t, tc.cause, e.Cause, tc.kind)
		assert.Equal(t, explain.Clear, e.Confidence, tc.kind)
	}
}

func TestExplainLocksRows(t *testing.T) {
	e := Explain(scrape.Locks, pgWindow(20, blocked), explain.Baseline{})
	require.GreaterOrEqual(t, len(e.Queries), 2)
	assert.Equal(t, explain.Query{Role: explain.Blocker, Digest: "42", Text: updateText, Seconds: 22}, e.Queries[0])
	assert.Equal(t, explain.Query{Role: explain.Waiter, Digest: "43", Text: selectText, Seconds: 19}, e.Queries[1])
	assert.Equal(t, []uint64{101}, e.BlockingSessions)
	assert.Contains(t, e.Evidence, "the blocking session was running: "+updateText)
	assert.Contains(t, e.Evidence, "the longest wait was up to 19 s")
	assert.Equal(t, "Find the blocking transaction in the blocker row and end it in the application, "+
		"or set idle_in_transaction_session_timeout.", e.Suggestion)
}

func TestExplainLocksIdleBlockerRow(t *testing.T) {
	e := Explain(scrape.Locks, pgWindow(20, idleBlocker), explain.Baseline{})
	require.NotEmpty(t, e.Queries)
	assert.Equal(t, explain.Blocker, e.Queries[0].Role)
	assert.Empty(t, e.Queries[0].Digest)
	assert.Equal(t, explain.IdleInTransaction, e.Queries[0].Text)
	assert.Equal(t, []uint64{102}, e.BlockingSessions)
}

func TestExplainLocksActiveBlockerWithoutQueryIDIsNotNamed(t *testing.T) {
	e := Explain(scrape.Locks, pgWindow(20, func(i int, s *sample.Sample) {
		idleBlocker(i, s)
		for k := range db(s).Waits {
			db(s).Waits[k].BlockingState = "active"
		}
	}), explain.Baseline{})
	for _, q := range e.Queries {
		assert.NotEqual(t, explain.Blocker, q.Role)
	}
}

func TestExplainLocksMostFrequentBlocker(t *testing.T) {
	e := Explain(scrape.Locks, pgWindow(20, func(i int, s *sample.Sample) {
		if i >= 15 {
			db(s).Waits = []sampler.Wait{{WaitingPID: 401, BlockingPID: 103, BlockingQueryID: "47", BlockingState: "active"}}
			return
		}
		db(s).Waits = []sampler.Wait{{WaitingPID: 402, BlockingPID: 104, BlockingQueryID: "48", BlockingState: "active"}}
	}), explain.Baseline{})
	require.NotEmpty(t, e.Queries)
	assert.Equal(t, "48", e.Queries[0].Digest)
	assert.Empty(t, e.Queries[0].Text, "no statement text for 48 in the window")
	assert.Equal(t, []uint64{104}, e.BlockingSessions)
}

func TestExplainLongTransactionSuggestion(t *testing.T) {
	e := Explain(scrape.LongTransaction, pgWindow(20, func(_ int, s *sample.Sample) {
		db(s).Activity.IdleInXact = 1
		db(s).Activity.OldestXactAgeS = new(600.0)
	}), explain.Baseline{})
	assert.Equal(t, "Long open transactions hold locks and stop vacuum from removing dead rows; commit or roll back "+
		"in the application, and consider idle_in_transaction_session_timeout.", e.Suggestion)
}

func TestExplainTempFilesTopStatements(t *testing.T) {
	e := Explain(scrape.Disk, pgWindow(20, func(i int, s *sample.Sample) {
		setRate(s, "temp_files", 20)
		if i == 0 {
			setRate(s, "temp_files", 0)
		}
		if i%5 == 0 {
			db(s).Statements = []sampler.Statement{stmt("44", selectText, 3, 2), stmt("45", updateText, 1, 2)}
		}
	}), explain.Baseline{})
	assert.Equal(t, explain.TempFiles, e.Cause)
	assert.Equal(t, "Statements are sorting or hashing on disk; check work_mem for the top statements.", e.Suggestion)
	require.Len(t, e.Queries, 2)
	assert.Equal(t, explain.Query{Role: explain.Top, Digest: "44", Text: selectText, Seconds: 12}, e.Queries[0])
	assert.Equal(t, []string{"44", "45"}, e.Digests)
}

func TestExplainTopStatementsRankBySummedSeconds(t *testing.T) {
	e := Explain(scrape.Unknown, pgWindow(20, func(i int, s *sample.Sample) {
		if i%5 != 0 {
			return
		}
		for d := range 30 {
			db(s).Statements = append(db(s).Statements, stmt(fmt.Sprint(1000+d), "SELECT $1", float64(d), 1))
		}
		db(s).Statements = append(db(s).Statements, sampler.Statement{QueryID: "9", Text: "SELECT $2"})
	}), explain.Baseline{})
	require.Len(t, e.Digests, 10)
	assert.Equal(t, "1029", e.Digests[0])
	assert.Equal(t, "1020", e.Digests[9])
	require.Len(t, e.Queries, 10)
	assert.InDelta(t, 116.0, e.Queries[0].Seconds, 1e-9)
}

func TestUnclearHasNoSuggestion(t *testing.T) {
	for _, k := range kinds {
		e := Explain(k, pgWindow(3, quiet), explain.Baseline{})
		assert.Equal(t, explain.Unclear, e.Confidence, k)
		assert.Empty(t, e.Suggestion, k)
		assert.NotEmpty(t, e.Evidence, k)
		e = Explain(k, nil, explain.Baseline{})
		assert.Equal(t, explain.Unclear, e.Confidence, k)
		assert.NotEmpty(t, e.Evidence, k)
	}
}

func TestSuggestionsArePostgreSQL(t *testing.T) {
	for c, text := range suggestions {
		for _, mysql := range []string{"innodb", "InnoDB", "KILL", "buffer pool", "SQL thread"} {
			assert.NotContains(t, text, mysql, c)
		}
	}
}

// TestExplainHasNoLiterals guards that pg_stat_activity.query has no path into an explanation: the only free text
// in the readings is the normalized pg_stat_statements text, and the only query fields are query ids.
func TestExplainHasNoLiterals(t *testing.T) {
	var strs, queries []string
	var walk func(typ reflect.Type)
	seen := make(map[reflect.Type]bool)
	walk = func(typ reflect.Type) {
		switch typ.Kind() {
		case reflect.Pointer, reflect.Slice, reflect.Array, reflect.Map:
			walk(typ.Elem())
			return
		case reflect.Interface:
			t.Errorf("free-form field of type %s", typ)
			return
		case reflect.Struct:
		default:
			return
		}
		if seen[typ] {
			return
		}
		seen[typ] = true
		for i := range typ.NumField() {
			f := typ.Field(i)
			name := typ.Name() + "." + f.Name
			if f.Type.Kind() == reflect.String {
				strs = append(strs, name)
			}
			if strings.Contains(f.Name, "Query") {
				queries = append(queries, name)
			}
			walk(f.Type)
		}
	}
	for _, typ := range []reflect.Type{reflect.TypeFor[sampler.Readings](), reflect.TypeFor[sampler.Activity](), reflect.TypeFor[sampler.Wait]()} {
		walk(typ)
	}
	assert.ElementsMatch(t, []string{"Wait.WaitingQueryID", "Wait.BlockingQueryID", "Statement.QueryID"}, queries)
	assert.ElementsMatch(t, []string{
		"Wait.WaitingQueryID", "Wait.BlockingQueryID", "Wait.BlockingState", "Statement.QueryID", "Statement.Text",
	}, strs)
}

func TestExplainReplicationDelayedStandby(t *testing.T) {
	for _, tc := range []struct {
		delay      float64
		confidence explain.Confidence
	}{{0, explain.Clear}, {300, explain.Likely}} {
		window := make([]sample.Sample, 20)
		for i := range window {
			s := pg(float64(i), sampler.Activity{Total: 10, ClientBackends: 10})
			db(&s).Replication = &sampler.Replication{
				InRecovery: true, Streaming: true, ReceiverExpected: true, ApplyDelayS: tc.delay, LagS: new(float64(300 + i)),
			}
			window[i] = s
		}
		e := explain.Explanation{}
		explainReplication(&e, window)
		assert.Equal(t, tc.confidence, e.Confidence, "delay %.0f", tc.delay)
	}
}
