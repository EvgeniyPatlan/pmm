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
	"slices"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
	"github.com/percona/pmm/agent/config"
)

// stormThenLocks is a connection storm from 100 s on, with a lock storm (59 blocked sessions) between from and to.
func stormThenLocks(from, to float64) pattern {
	return func(t float64) sample.Sample {
		s := calm(t)
		if t >= 1_800_000_100 {
			my(&s).Status["Threads_connected"] = 130
		}
		if t >= from && t < to {
			my(&s).Status["Threads_running"] = 60
			my(&s).Status["Innodb_row_lock_current_waits"] = 59
			my(&s).LockPairs = []sampler.LockPair{{Waiting: 2, Blocking: 1}}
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

// rampThenLocks is many threads running from 100 s on, which has no type, with a lock pile-up from 130 s on.
func rampThenLocks(t float64) sample.Sample {
	s := calm(t)
	if t >= 1_800_000_100 {
		my(&s).Status["Threads_running"] = 60
	}
	if t >= 1_800_000_130 {
		my(&s).Status["Innodb_row_lock_current_waits"] = 59
		my(&s).LockPairs = []sampler.LockPair{{Waiting: 2, Blocking: 1}}
	}
	return s
}

func TestUnknownIncidentTakesItsType(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, rampThenLocks)
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	st.run(t, 0, 130)
	types, _ := st.incidents(t)
	require.Len(t, types, 1)
	var id string
	for k, typ := range types {
		id = k
		require.Equal(t, "unknown", typ)
	}
	require.False(t, st.bursting(), "an unknown incident does not burst")
	st.run(t, 130, 130+detect.RetypeConfirm+1)
	types, _ = st.incidents(t)
	assert.Equal(t, map[string]string{id: "locks"}, types, "relabelled in place after the confirm, without the 60 s wait")
	st.run(t, 130+detect.RetypeConfirm+1, 250)
	types, ended := st.incidents(t)
	assert.Equal(t, map[string]string{id: "locks"}, types, "one event, one incident")
	assert.False(t, ended[id])
	assert.Equal(t, map[string]float64{"locks": 1}, activeTypes(t, st))
	bursts := gathered(t, st.m.metrics, "atc_bursts_total")
	require.Len(t, bursts, 1)
	assert.InDelta(t, 1, bursts[0].GetCounter().GetValue(), 0, "one burst, from the typed incident")
}

func TestHandoverKeepsAnotherServicesBurst(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, stormThenLocks(1_800_000_280, 1e12))
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	st.run(t, 0, 280+detect.RetypeConfirm-1)
	types, _ := st.incidents(t)
	require.Len(t, types, 1)
	require.True(t, st.s.burstOn)
	db2, err := st.h.d.targets("db2")
	require.NoError(t, err)
	require.NoError(t, st.m.setBurst("db2", &scrape.Job{Target: db2[0], Kind: scrape.Disk}))
	st.at(t, 280+detect.RetypeConfirm-1)
	types, _ = st.incidents(t)
	require.Len(t, types, 2, "the type changed this second")
	assert.Equal(t, "db2", st.m.burstOwner, "db2 keeps the host burst")
	assert.Equal(t, scrape.Disk, st.m.burstJob.Kind)
	assert.False(t, st.s.burstOn, "db1 stopped its burst and the guards refused a new one")
}

func TestCaptureEndResetsRetyper(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, locks(1_800_000_100, 1_800_000_150))
	st.run(t, 0, 140)
	require.NotNil(t, st.s.capture)
	st.run(t, 140, 300)
	require.Nil(t, st.s.capture)
	assert.Equal(t, *detect.NewRetyper(), *st.s.retype, "no type or run is left over from the ended capture")
}

// sparseP99 reports p99 every second for 40 s, then 100 ms only every 5 s until 90 s, then 10 ms at 100 s.
func sparseP99(t float64) sample.Sample {
	s := calm(t)
	sec := int(t - 1_800_000_000)
	switch {
	case sec < 40:
		my(&s).P99 = new(0.010)
	case sec < 90 && sec%5 == 0:
		my(&s).P99 = new(0.100)
	case sec == 100:
		my(&s).P99 = new(0.010)
	}
	return s
}

func TestCarriedP99StaysOutOfNormals(t *testing.T) {
	p99 := slices.Index(detect.Signals[:], "p99_ms")
	st := newStepper(t, config.ATCModeRules, sparseP99)
	st.run(t, 0, 43)
	assert.Greater(t, st.s.view.Ratios[p99], 4.0, "the carried report still counts for the rules")
	st.run(t, 43, 101)
	assert.InDelta(t, 1, st.s.view.Ratios[p99], 0.01, "ten 100 ms reports against forty 10 ms ones leave the normal at 10 ms")
}

// The exported latency follows the carried p99: the sampler reports it every 5 s, and a scrape that always lands on
// one of the four seconds in between used to find no atc_latency_seconds at all (demo of 2026-12-11).
func TestExportedLatencyIsCarriedBetweenReports(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, sparseP99)
	st.run(t, 0, 43)
	require.NotNil(t, st.s.view.P99, "two seconds after the 100 ms report")
	assert.InDelta(t, 0.100, *st.s.view.P99, 1e-9)
	st.run(t, 43, 101)
	require.NotNil(t, st.s.view.P99, "the 10 ms report at 100 s")
	assert.InDelta(t, 0.010, *st.s.view.P99, 1e-9)
	st.run(t, 101, 121)
	assert.Nil(t, st.s.view.P99, "past the carry after the last report at 100 s")
}
