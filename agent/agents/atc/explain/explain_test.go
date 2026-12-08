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

package explain

import (
	"fmt"
	"strings"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/sampler"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

func f(v float64) *float64 { return &v }
func n(v int64) *int64     { return &v }

func base(t float64) sampler.Sample {
	return sampler.Sample{
		Time:           t,
		Status:         map[string]float64{"Threads_running": 3, "Threads_connected": 20, "Innodb_row_lock_current_waits": 0},
		Rates:          map[string]*float64{"Questions": f(500), "Innodb_rows_read": f(1000), "Aborted_connects": f(0)},
		MaxConnections: 151,
	}
}

func window(seconds int, edit func(i int, s *sampler.Sample)) []sampler.Sample {
	out := make([]sampler.Sample, 0, seconds)
	for i := range seconds {
		s := base(float64(i))
		edit(i, &s)
		out = append(out, s)
	}
	return out
}

func locked(i int, s *sampler.Sample) {
	s.Status["Innodb_row_lock_current_waits"] = 40
	s.Sessions = []sampler.Session{
		{ID: 77, ThreadID: 1077, User: "app_secret_user", Host: "10.9.9.9", Command: "Query", State: "updating",
			TimeS: int64(i), Digest: "d-upd", DigestText: "UPDATE `t` SET `v` = ? WHERE `id` = ?"},
	}
	for w := range 40 {
		s.LockPairs = append(s.LockPairs, sampler.LockPair{Waiting: int64(2000 + w), Blocking: 1077})
	}
}

func TestExplainLocks(t *testing.T) {
	e := Explain(scrape.Locks, window(20, locked))
	assert.Equal(t, LockContention, e.Cause)
	assert.Equal(t, Clear, e.Confidence)
	joined := strings.Join(e.Evidence, "\n")
	assert.Contains(t, joined, "UPDATE `t` SET `v` = ? WHERE `id` = ?")
	assert.Contains(t, joined, "40")
	assert.Equal(t, suggestions[LockContention], e.Suggestion)
	assert.Equal(t, []uint64{77}, e.BlockingSessions)
}

func TestExplainLocksIdleBlocker(t *testing.T) {
	e := Explain(scrape.Locks, window(20, func(i int, s *sampler.Sample) {
		locked(i, s)
		s.Sessions = nil
	}))
	assert.Equal(t, LockContention, e.Cause)
	assert.Contains(t, strings.Join(e.Evidence, "\n"), "idle")
	assert.Empty(t, e.BlockingSessions)
}

func TestUnclearHasNoSuggestion(t *testing.T) {
	for _, k := range []scrape.Kind{scrape.Locks, scrape.Connections, scrape.Disk, scrape.QueryPlan, scrape.Replication, scrape.Memory, scrape.Unknown} {
		e := Explain(k, window(3, func(int, *sampler.Sample) {}))
		assert.Equal(t, Unclear, e.Confidence, k)
		assert.Empty(t, e.Suggestion, k)
		assert.NotEmpty(t, e.Evidence, k)
	}
	e := Explain(scrape.Locks, nil)
	assert.Equal(t, Unclear, e.Confidence)
}

func TestDigestsCapped(t *testing.T) {
	e := Explain(scrape.Unknown, window(5, func(i int, s *sampler.Sample) {
		for d := range 30 {
			s.Digests = append(s.Digests, sampler.Digest{Schema: "db", Digest: fmt.Sprintf("d%02d", d),
				Text: "SELECT ?", CountDelta: n(1), SecondsDelta: f(float64(d))})
		}
	}))
	require.Len(t, e.Digests, 10)
	assert.Equal(t, "d29", e.Digests[0])
	assert.Equal(t, "d20", e.Digests[9])
}

func TestNoLiteralsInExplanation(t *testing.T) {
	for _, k := range []scrape.Kind{scrape.Locks, scrape.Connections, scrape.Unknown} {
		e := Explain(k, window(20, locked))
		joined := strings.Join(append(e.Evidence, e.Suggestion), "\n")
		assert.NotContains(t, joined, "app_secret_user")
		assert.NotContains(t, joined, "10.9.9.9")
		assert.NotContains(t, joined, "1077")
		assert.NotContains(t, joined, "77 ")
	}
}

func TestExplainConnections(t *testing.T) {
	e := Explain(scrape.Connections, window(20, func(i int, s *sampler.Sample) { s.Status["Threads_connected"] = 140 }))
	assert.Equal(t, ConnectionStorm, e.Cause)
	assert.Equal(t, Clear, e.Confidence)
	assert.Equal(t, suggestions[ConnectionStorm], e.Suggestion)
	assert.Contains(t, strings.Join(e.Evidence, "\n"), "140 of 151")

	e = Explain(scrape.Connections, window(20, func(i int, s *sampler.Sample) { s.Rates["Aborted_connects"] = f(30) }))
	assert.Equal(t, Likely, e.Confidence)
}

func TestExplainDisk(t *testing.T) {
	e := Explain(scrape.Disk, window(20, func(i int, s *sampler.Sample) {
		if i%5 == 0 {
			s.Host = &sampler.Host{DiskBusy: f(0.97)}
		}
	}))
	assert.Equal(t, DiskSaturation, e.Cause)
	assert.Equal(t, Clear, e.Confidence)
	assert.Contains(t, strings.Join(e.Evidence, "\n"), "97%")
}

func TestExplainPlanRegression(t *testing.T) {
	e := Explain(scrape.QueryPlan, window(20, func(i int, s *sampler.Sample) {
		if i%5 == 0 {
			s.Digests = []sampler.Digest{
				{Digest: "slow", Text: "SELECT * FROM `t` WHERE `v` = ?", CountDelta: n(10), SecondsDelta: f(4)},
				{Digest: "fast", Text: "SELECT ?", CountDelta: n(100), SecondsDelta: f(0.5)},
			}
		}
	}))
	assert.Equal(t, PlanRegression, e.Cause)
	assert.Equal(t, Clear, e.Confidence)
	assert.Equal(t, []string{"slow", "fast"}, e.Digests)
	assert.Contains(t, strings.Join(e.Evidence, "\n"), "SELECT * FROM `t` WHERE `v` = ?")
}

func TestExplainReplication(t *testing.T) {
	e := Explain(scrape.Replication, window(20, func(i int, s *sampler.Sample) {
		if i%10 == 0 {
			s.Replication = &sampler.Replication{IORunning: "Yes", SQLRunning: "No"}
		}
	}))
	assert.Equal(t, ReplicationLag, e.Cause)
	assert.Equal(t, Clear, e.Confidence)

	e = Explain(scrape.Replication, window(20, func(i int, s *sampler.Sample) {
		if i%10 == 0 {
			s.Replication = &sampler.Replication{IORunning: "Yes", SQLRunning: "Yes", LagSeconds: f(float64(10 + 3*i))}
		}
	}))
	assert.Equal(t, Likely, e.Confidence)
}

func TestExplainMemory(t *testing.T) {
	e := Explain(scrape.Memory, window(20, func(i int, s *sampler.Sample) {
		if i%5 == 0 {
			s.Host = &sampler.Host{MemAvailableBytes: f(30 << 20), MemTotalBytes: f(1 << 30), SwapUsedBytes: f(200 << 20)}
		}
	}))
	assert.Equal(t, MemoryPressure, e.Cause)
	assert.Equal(t, Clear, e.Confidence)
	assert.Contains(t, strings.Join(e.Evidence, "\n"), "swap")
}
