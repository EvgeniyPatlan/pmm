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

package atc

import (
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/sampler"
	"github.com/percona/pmm/agent/config"
)

// stormThenLocks is a connection storm from 100 s on, with a lock storm (59 blocked sessions) between from and to.
func stormThenLocks(from, to float64) pattern {
	return func(t float64) sampler.Sample {
		s := calm(t)
		if t >= 1_800_000_100 {
			s.Status["Threads_connected"] = 130
		}
		if t >= from && t < to {
			s.Status["Threads_running"] = 60
			s.Status["Innodb_row_lock_current_waits"] = 59
			s.LockPairs = []sampler.LockPair{{Waiting: 2, Blocking: 1}}
		}
		return s
	}
}

// incidents returns the type of each incident the metrics export, by id, and which ids have ended.
func (st *stepper) incidents(t *testing.T) (map[string]string, map[string]bool) {
	t.Helper()
	types, ended := make(map[string]string), make(map[string]bool)
	for _, m := range gathered(t, st.m.metrics, "atc_incident_info") {
		types[label(m, "id")] = label(m, "type")
	}
	for _, m := range gathered(t, st.m.metrics, "atc_incident_end_timestamp_seconds") {
		ended[label(m, "id")] = true
	}
	return types, ended
}

func (st *stepper) run(t *testing.T, from, to int) {
	t.Helper()
	for sec := from; sec < to; sec++ {
		st.at(t, sec)
	}
}

func activeTypes(t *testing.T, st *stepper) map[string]float64 {
	t.Helper()
	out := make(map[string]float64)
	for _, m := range gathered(t, st.m.metrics, "atc_incident_active") {
		out[label(m, "type")] = m.GetGauge().GetValue()
	}
	return out
}

func TestLockStormDuringConnectionIncident(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, stormThenLocks(1_800_000_280, 1e12))
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	st.run(t, 0, 280)
	types, _ := st.incidents(t)
	require.Len(t, types, 1)
	for _, typ := range types {
		require.Equal(t, "connections", typ)
	}
	require.True(t, st.bursting())
	st.run(t, 280, 300)
	types, ended := st.incidents(t)
	require.Len(t, types, 2, "the lock storm is its own incident")
	byType := make(map[string]string)
	for id, typ := range types {
		byType[typ] = id
	}
	assert.True(t, ended[byType["connections"]], "the connections incident ended")
	assert.False(t, ended[byType["locks"]])
	assert.Equal(t, map[string]float64{"connections": 0, "locks": 1}, activeTypes(t, st))
	require.True(t, st.bursting(), "the running burst carries over to the new incident")
	assert.Contains(t, st.h.vm.last(), "engine_innodb_status", "with the locks collectors")
	bursts := gathered(t, st.m.metrics, "atc_bursts_total")
	require.Len(t, bursts, 1)
	assert.InDelta(t, 1, bursts[0].GetCounter().GetValue(), 0, "no extra burst")
	sec := 300
	for ; st.bursting() && sec < 1000; sec++ {
		st.at(t, sec)
	}
	assert.InDelta(t, 400, sec, 3, "the length guard still counts from the first burst start")
}

func TestLockStormAfterBurstIsSpent(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, stormThenLocks(1_800_000_450, 1e12))
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	st.run(t, 0, 500)
	types, _ := st.incidents(t)
	assert.Len(t, types, 2)
	assert.Equal(t, 1.0, activeTypes(t, st)["locks"])
	assert.False(t, st.bursting(), "the cooldown guard refuses a second burst")
	assert.Positive(t, st.h.logged("blocked by the cooldown guard"))
}

func TestSameTypeKeepsOneIncident(t *testing.T) {
	for name, p := range map[string]pattern{
		"locks":       locks(1_800_000_100, 1e12),
		"connections": stormThenLocks(1e12, 1e12),
	} {
		t.Run(name, func(t *testing.T) {
			st := newStepper(t, config.ATCModeRules, p)
			st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
			st.run(t, 0, 600)
			types, _ := st.incidents(t)
			assert.Len(t, types, 1)
		})
	}
}

func TestBriefLockBlipKeepsIncident(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, stormThenLocks(1_800_000_280, 1_800_000_285))
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	st.run(t, 0, 400)
	types, ended := st.incidents(t)
	require.Len(t, types, 1)
	for _, typ := range types {
		assert.Equal(t, "connections", typ)
	}
	assert.Empty(t, ended)
}
