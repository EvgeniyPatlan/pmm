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

package mysql

import (
	"fmt"
	"strings"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/explain"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

func my(s *sample.Sample) *sampler.Status {
	st := sampler.Of(*s)
	if st == nil {
		st = &sampler.Status{}
		s.DB = st
	}
	return st
}

func base(t float64) sample.Sample {
	return sample.Sample{
		Time:           t,
		MaxConnections: 151,
		DB: &sampler.Status{
			Status: map[string]float64{"Threads_running": 3, "Threads_connected": 20, "Innodb_row_lock_current_waits": 0},
			Rates:  map[string]*float64{"Questions": new(float64(500)), "Innodb_rows_read": new(float64(1000)), "Aborted_connects": new(float64(0))},
		},
	}
}

func window(seconds int, edit func(i int, s *sample.Sample)) []sample.Sample {
	out := make([]sample.Sample, 0, seconds)
	for i := range seconds {
		s := base(float64(i))
		edit(i, &s)
		out = append(out, s)
	}
	return out
}

func locked(i int, s *sample.Sample) {
	my(s).Status["Innodb_row_lock_current_waits"] = 40
	my(s).Sessions = []sampler.Session{
		{
			ID: 77, ThreadID: 1077, User: "app_secret_user", Host: "10.9.9.9", Command: "Query", State: "updating",
			TimeS: int64(i), Digest: "d-upd", DigestText: "UPDATE `t` SET `v` = ? WHERE `id` = ?",
		},
	}
	for w := range 40 {
		my(s).LockPairs = append(my(s).LockPairs, sampler.LockPair{Waiting: int64(2000 + w), Blocking: 1077})
	}
}

func TestExplainLocks(t *testing.T) {
	e := Explain(scrape.Locks, window(20, locked), explain.Baseline{})
	assert.Equal(t, explain.LockContention, e.Cause)
	assert.Equal(t, explain.Clear, e.Confidence)
	joined := strings.Join(e.Evidence, "\n")
	assert.Contains(t, joined, "UPDATE `t` SET `v` = ? WHERE `id` = ?")
	assert.Contains(t, joined, "40")
	assert.Equal(t, explain.Suggestion(explain.LockContention), e.Suggestion)
	assert.Equal(t, []uint64{77}, e.BlockingSessions)
}

func TestExplainLocksIdleBlocker(t *testing.T) {
	e := Explain(scrape.Locks, window(20, func(i int, s *sample.Sample) {
		locked(i, s)
		my(s).Sessions = nil
	}), explain.Baseline{})
	assert.Equal(t, explain.LockContention, e.Cause)
	assert.Contains(t, strings.Join(e.Evidence, "\n"), "idle")
	assert.Empty(t, e.BlockingSessions)
}

func TestUnclearHasNoSuggestion(t *testing.T) {
	for _, k := range []scrape.Kind{scrape.Locks, scrape.Connections, scrape.Disk, scrape.QueryPlan, scrape.Replication, scrape.Memory, scrape.Unknown} {
		e := Explain(k, window(3, func(int, *sample.Sample) {}), explain.Baseline{})
		assert.Equal(t, explain.Unclear, e.Confidence, k)
		assert.Empty(t, e.Suggestion, k)
		assert.NotEmpty(t, e.Evidence, k)
	}
	e := Explain(scrape.Locks, nil, explain.Baseline{})
	assert.Equal(t, explain.Unclear, e.Confidence)
}

func TestDigestsCapped(t *testing.T) {
	e := Explain(scrape.Unknown, window(5, func(_ int, s *sample.Sample) {
		for d := range 30 {
			my(s).Digests = append(my(s).Digests, sampler.Digest{
				Schema: "db", Digest: fmt.Sprintf("d%02d", d),
				Text: "SELECT ?", CountDelta: new(int64(1)), SecondsDelta: new(float64(d)),
			})
		}
	}), explain.Baseline{})
	require.Len(t, e.Digests, 10)
	assert.Equal(t, "d29", e.Digests[0])
	assert.Equal(t, "d20", e.Digests[9])
}

func TestNoLiteralsInExplanation(t *testing.T) {
	for _, k := range []scrape.Kind{scrape.Locks, scrape.Connections, scrape.Unknown} {
		e := Explain(k, window(20, locked), explain.Baseline{})
		joined := strings.Join(append(e.Evidence, e.Suggestion), "\n")
		assert.NotContains(t, joined, "app_secret_user")
		assert.NotContains(t, joined, "10.9.9.9")
		assert.NotContains(t, joined, "1077")
		assert.NotContains(t, joined, "77 ")
	}
}

func TestExplainConnections(t *testing.T) {
	e := Explain(scrape.Connections, window(20, func(_ int, s *sample.Sample) { my(s).Status["Threads_connected"] = 140 }), explain.Baseline{})
	assert.Equal(t, explain.ConnectionStorm, e.Cause)
	assert.Equal(t, explain.Clear, e.Confidence)
	assert.Equal(t, explain.Suggestion(explain.ConnectionStorm), e.Suggestion)
	assert.Contains(t, strings.Join(e.Evidence, "\n"), "140 of 151")

	e = Explain(scrape.Connections, window(20, func(_ int, s *sample.Sample) { my(s).Rates["Aborted_connects"] = new(float64(30)) }), explain.Baseline{})
	assert.Equal(t, explain.Likely, e.Confidence)
}

func TestExplainDisk(t *testing.T) {
	e := Explain(scrape.Disk, window(20, func(i int, s *sample.Sample) {
		if i%5 == 0 {
			s.Host = &sample.Host{DiskBusy: new(float64(0.97))}
		}
	}), explain.Baseline{})
	assert.Equal(t, explain.DiskSaturation, e.Cause)
	assert.Equal(t, explain.Clear, e.Confidence)
	assert.Contains(t, strings.Join(e.Evidence, "\n"), "97%")
}

func TestExplainSlowDiskWrites(t *testing.T) {
	slowFrom := func(from int) []sample.Sample {
		return window(20, func(i int, s *sample.Sample) {
			if i%5 != 0 {
				return
			}
			s.Host = &sample.Host{DiskBusy: new(float64(0.85)), DiskWriteLatencyMs: new(float64(0.5))}
			if i >= from {
				s.Host.DiskWriteLatencyMs = new(float64(5.2))
			}
		})
	}
	e := Explain(scrape.Disk, slowFrom(5), explain.Baseline{DiskWriteMs: new(float64(0.5))})
	assert.Equal(t, explain.SlowDiskWrites, e.Cause)
	assert.Equal(t, explain.Clear, e.Confidence)
	evidence := strings.Join(e.Evidence, "\n")
	assert.Contains(t, evidence, "disk writes took 5.2 ms at peak against a normal of 0.5 ms")
	assert.Contains(t, evidence, "disk busy peaked at 85%")
	assert.Equal(t, explain.Suggestion(explain.SlowDiskWrites), e.Suggestion)
	assert.Contains(t, e.Suggestion, "fsync")

	e = Explain(scrape.Disk, slowFrom(15), explain.Baseline{DiskWriteMs: new(float64(0.5))})
	assert.Equal(t, explain.SlowDiskWrites, e.Cause)
	assert.Equal(t, explain.Likely, e.Confidence, "one slow reading")

	e = Explain(scrape.Disk, slowFrom(5), explain.Baseline{})
	assert.Equal(t, explain.DiskSaturation, e.Cause, "no normal: busy time is the only evidence")
	assert.Equal(t, explain.Likely, e.Confidence)

	e = Explain(scrape.Disk, slowFrom(5), explain.Baseline{DiskWriteMs: new(float64(2))})
	assert.Equal(t, explain.DiskSaturation, e.Cause, "5.2 ms is under 4x a 2 ms normal")
}

func TestExplainPlanRegression(t *testing.T) {
	e := Explain(scrape.QueryPlan, window(20, func(i int, s *sample.Sample) {
		if i%5 == 0 {
			my(s).Digests = []sampler.Digest{
				{Digest: "slow", Text: "SELECT `v` FROM `t` WHERE `v` = ?", CountDelta: new(int64(10)), SecondsDelta: new(float64(4))},
				{Digest: "fast", Text: "SELECT ?", CountDelta: new(int64(100)), SecondsDelta: new(float64(0.5))},
			}
		}
	}), explain.Baseline{})
	assert.Equal(t, explain.PlanRegression, e.Cause)
	assert.Equal(t, explain.Clear, e.Confidence)
	assert.Equal(t, []string{"slow", "fast"}, e.Digests)
	assert.Contains(t, strings.Join(e.Evidence, "\n"), "SELECT `v` FROM `t` WHERE `v` = ?")
}

func TestExplainReplication(t *testing.T) {
	e := Explain(scrape.Replication, window(20, func(i int, s *sample.Sample) {
		if i%10 == 0 {
			my(s).Replication = &sampler.Replication{IORunning: "Yes", SQLRunning: "No"}
		}
	}), explain.Baseline{})
	assert.Equal(t, explain.ReplicationLag, e.Cause)
	assert.Equal(t, explain.Clear, e.Confidence)

	e = Explain(scrape.Replication, window(20, func(i int, s *sample.Sample) {
		if i%10 == 0 {
			my(s).Replication = &sampler.Replication{IORunning: "Yes", SQLRunning: "Yes", LagSeconds: new(float64(10 + 3*i))}
		}
	}), explain.Baseline{})
	assert.Equal(t, explain.Likely, e.Confidence)
}

func TestExplainMemory(t *testing.T) {
	e := Explain(scrape.Memory, window(20, func(i int, s *sample.Sample) {
		if i%5 == 0 {
			s.Host = &sample.Host{MemAvailableBytes: new(float64(30 << 20)), MemTotalBytes: new(float64(1 << 30)), SwapUsedBytes: new(float64(200 << 20))}
		}
	}), explain.Baseline{})
	assert.Equal(t, explain.MemoryPressure, e.Cause)
	assert.Equal(t, explain.Clear, e.Confidence)
	assert.Contains(t, strings.Join(e.Evidence, "\n"), "swap")
}

// lockedWithWaiters adds sessions for two of the waiters: two runs of one INSERT digest and one DELETE.
func lockedWithWaiters(i int, s *sample.Sample) {
	locked(i, s)
	my(s).Sessions = append(my(s).Sessions,
		sampler.Session{
			ID: 90, ThreadID: 2000, User: "app_secret_user", Host: "10.9.9.9", Command: "Query",
			TimeS: int64(i / 2), Digest: "d-ins", DigestText: "INSERT INTO `t` VALUES (?)",
		},
		sampler.Session{
			ID: 91, ThreadID: 2001, User: "app_secret_user", Host: "10.9.9.9", Command: "Query",
			TimeS: int64(i), Digest: "d-ins", DigestText: "INSERT INTO `t` VALUES (?)",
		},
		sampler.Session{
			ID: 92, ThreadID: 2002, User: "app_secret_user", Host: "10.9.9.9", Command: "Query",
			TimeS: 3, Digest: "d-del", DigestText: "DELETE FROM `t` WHERE `id` = ?",
		},
		sampler.Session{
			ID: 93, ThreadID: 5000, User: "other", Host: "10.9.9.9", Command: "Query",
			TimeS: 50, Digest: "d-other", DigestText: "SELECT ?",
		},
	)
	my(s).Digests = []sampler.Digest{
		{Digest: "d-upd", Text: "UPDATE `t` SET `v` = ? WHERE `id` = ?", CountDelta: new(int64(1)), SecondsDelta: new(float64(2))},
		{Digest: "d-sel", Text: "SELECT * FROM `t`", CountDelta: new(int64(5)), SecondsDelta: new(float64(1))},
	}
}

func roles(qs []explain.Query, r explain.Role) []explain.Query {
	var out []explain.Query
	for _, q := range qs {
		if q.Role == r {
			out = append(out, q)
		}
	}
	return out
}

func TestQueriesOfLockIncident(t *testing.T) {
	e := Explain(scrape.Locks, window(20, lockedWithWaiters), explain.Baseline{})
	assert.Equal(t, []explain.Query{{Role: explain.Blocker, Digest: "d-upd", Text: "UPDATE `t` SET `v` = ? WHERE `id` = ?", Seconds: 19}},
		roles(e.Queries, explain.Blocker))
	assert.Equal(t, []explain.Query{
		{Role: explain.Waiter, Digest: "d-ins", Text: "INSERT INTO `t` VALUES (?)", Seconds: 19},
		{Role: explain.Waiter, Digest: "d-del", Text: "DELETE FROM `t` WHERE `id` = ?", Seconds: 3},
	}, roles(e.Queries, explain.Waiter), "waiters of the blocker only, one per digest, longest first")
	assert.Equal(t, []explain.Query{
		{Role: explain.Top, Digest: "d-upd", Text: "UPDATE `t` SET `v` = ? WHERE `id` = ?", Seconds: 40},
		{Role: explain.Top, Digest: "d-sel", Text: "SELECT * FROM `t`", Seconds: 20},
	}, roles(e.Queries, explain.Top))
}

func TestQueriesIdleBlockerWithNothingKnownIsIdleInTransaction(t *testing.T) {
	e := Explain(scrape.Locks, window(20, func(i int, s *sample.Sample) {
		lockedWithWaiters(i, s)
		my(s).Sessions = my(s).Sessions[1:]
	}), explain.Baseline{})
	assert.Equal(t, []explain.Query{{Role: explain.Blocker, Text: explain.IdleInTransaction, Seconds: 19}}, roles(e.Queries, explain.Blocker),
		"no digest; the value is how long the lock waits were seen")
	assert.Len(t, roles(e.Queries, explain.Waiter), 2)
}

func TestQueriesIdleBlockerNamesItsLastStatement(t *testing.T) {
	e := Explain(scrape.Locks, window(20, func(i int, s *sample.Sample) {
		lockedWithWaiters(i, s)
		my(s).Sessions = my(s).Sessions[1:]
		if i%5 == 0 {
			my(s).Blockers = []sampler.Blocker{
				{ThreadID: 1077, Digest: "d-upd", DigestText: "UPDATE `t` SET `v` = ? WHERE `id` = ?", TrxAgeS: new(int64(30 + i))},
				{ThreadID: 4242, Digest: "d-x", DigestText: "DELETE FROM `x`", TrxAgeS: new(int64(999))},
			}
		}
	}), explain.Baseline{})
	assert.Equal(t, []explain.Query{{Role: explain.Blocker, Digest: "d-upd", Text: "UPDATE `t` SET `v` = ? WHERE `id` = ?", Seconds: 45}},
		roles(e.Queries, explain.Blocker), "the blocker's own last statement and its transaction's age")
	assert.Contains(t, strings.Join(e.Evidence, "\n"), "idle in an open transaction; its last statement: UPDATE `t`")
}

func TestQueriesIdleBlockerWithOnlyItsAge(t *testing.T) {
	e := Explain(scrape.Locks, window(20, func(i int, s *sample.Sample) {
		locked(i, s)
		my(s).Sessions = nil
		my(s).Blockers = []sampler.Blocker{{ThreadID: 1077, TrxAgeS: new(int64(100 + i))}}
	}), explain.Baseline{})
	assert.Equal(t, []explain.Query{{Role: explain.Blocker, Text: explain.IdleInTransaction, Seconds: 119}}, roles(e.Queries, explain.Blocker))
}

func TestQueriesRunningBlockerTakesTheLongerOfRunAndTransaction(t *testing.T) {
	e := Explain(scrape.Locks, window(20, func(i int, s *sample.Sample) {
		lockedWithWaiters(i, s)
		my(s).Blockers = []sampler.Blocker{{ThreadID: 1077, Digest: "d-old", DigestText: "INSERT INTO `t` VALUES (?)", TrxAgeS: new(int64(60))}}
	}), explain.Baseline{})
	assert.Equal(t, []explain.Query{{Role: explain.Blocker, Digest: "d-upd", Text: "UPDATE `t` SET `v` = ? WHERE `id` = ?", Seconds: 60}},
		roles(e.Queries, explain.Blocker), "a running statement is named before the read one")
}

func TestQueriesCapped(t *testing.T) {
	e := Explain(scrape.Locks, window(5, func(i int, s *sample.Sample) {
		locked(i, s)
		for w := range 8 {
			my(s).Sessions = append(my(s).Sessions, sampler.Session{
				ThreadID: int64(2000 + w), TimeS: int64(w),
				Digest: fmt.Sprintf("w%d", w), DigestText: "SELECT ?",
			})
		}
		for d := range 30 {
			my(s).Digests = append(my(s).Digests, sampler.Digest{
				Digest: fmt.Sprintf("d%02d", d), Text: "SELECT ?",
				CountDelta: new(int64(1)), SecondsDelta: new(float64(d)),
			})
		}
	}), explain.Baseline{})
	require.Len(t, e.Queries, 10)
	assert.Len(t, roles(e.Queries, explain.Blocker), 1)
	assert.Len(t, roles(e.Queries, explain.Waiter), 3)
	assert.Equal(t, "w7", roles(e.Queries, explain.Waiter)[0].Digest)
	assert.Equal(t, "d29", roles(e.Queries, explain.Top)[0].Digest)
	assert.Len(t, e.Digests, 10, "the digest-time series keep their own cap")
}

func TestQueriesCarryNoSessionDetails(t *testing.T) {
	e := Explain(scrape.Locks, window(20, lockedWithWaiters), explain.Baseline{})
	got := fmt.Sprintf("%+v", e.Queries)
	for _, secret := range []string{"app_secret_user", "10.9.9.9", "1077", "2001", ":90", ":77"} {
		assert.NotContains(t, got, secret)
	}
}

func TestLockSuggestionIsSQLADBACanRun(t *testing.T) {
	got := explain.Suggestion(explain.LockContention)
	assert.Contains(t, got, "SELECT * FROM sys.innodb_lock_waits")
	assert.Contains(t, got, "information_schema.innodb_trx")
	assert.NotContains(t, got, "local command")
	assert.NotContains(t, got, "pmm-agent")
}
