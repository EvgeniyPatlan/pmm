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

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/config"
)

// slowCommits is the 2026-12-11 lab episode: p99 from 25 ms to 150 ms for two minutes from each start,
// with nothing else changed, so the incident has no type.
func slowCommits(starts ...float64) pattern {
	return func(t float64) sample.Sample {
		s := calm(t)
		my(&s).P99 = new(0.025)
		for _, from := range starts {
			if t >= from && t < from+120 {
				my(&s).P99 = new(0.150)
			}
		}
		return s
	}
}

// unclearLocks is a row-lock pile-up from 100 s on with no lock pairs read, so its explanation is unclear.
func unclearLocks(t float64) sample.Sample {
	s := calm(t)
	if t >= 1_800_000_100 {
		my(&s).Status["Threads_running"] = 30
		my(&s).Status["Innodb_row_lock_current_waits"] = 40
	}
	return s
}

// info returns the type and confidence of each incident the metrics export, by id.
func (st *stepper) info(t *testing.T) map[string][2]string {
	t.Helper()
	out := make(map[string][2]string)
	for _, m := range gathered(t, st.m.metrics, "atc_incident_info") {
		out[label(m, "id")] = [2]string{label(m, "type"), label(m, "confidence")}
	}
	return out
}

func (st *stepper) burstCount(t *testing.T) float64 {
	t.Helper()
	bursts := gathered(t, st.m.metrics, "atc_bursts_total")
	if len(bursts) == 0 {
		return 0
	}
	return bursts[0].GetCounter().GetValue()
}

func TestUnknownIncidentIsRecordedWithoutBurst(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, slowCommits(1_800_000_100))
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	assert.True(t, st.opens(t, 0, 200))
	require.Equal(t, map[string][2]string{"db1-1800000109": {"unknown", "unclear"}}, st.info(t),
		"the p99 rise opened an unknown incident after the 10 s confirm")
	assert.NotEmpty(t, gathered(t, st.m.metrics, "atc_incident_signal_value"), "with its evidence")
	assert.False(t, st.bursting())
	assert.Zero(t, st.burstCount(t))
	assert.Positive(t, st.h.logged("No burst for capture"))
}

func TestTypedUnclearIncidentGetsBurst(t *testing.T) {
	// A known type with thin evidence is still a real fault (the demo's query-plan fault was plan/unclear):
	// only type unknown is kept off the burst budget.
	st := newStepper(t, config.ATCModeRules, unclearLocks)
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	assert.True(t, st.opens(t, 0, 200))
	for _, tc := range st.info(t) {
		assert.Equal(t, [2]string{"locks", "unclear"}, tc)
	}
	assert.True(t, st.bursting())
	assert.InDelta(t, 1, st.burstCount(t), 0)
}

func TestUnknownIncidentsLeaveTheBurstBudget(t *testing.T) {
	// Like the demo: two unknown episodes 15 minutes apart, then a real lock fault.
	slow := slowCommits(1_800_000_100, 1_800_001_000)
	pile := locks(1_800_001_400, 1e12)
	st := newStepper(t, config.ATCModeRules, func(t float64) sample.Sample {
		if t >= 1_800_001_400 {
			return pile(t)
		}
		return slow(t)
	})
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	st.run(t, 0, 1400)
	require.Len(t, st.info(t), 2)
	assert.Zero(t, st.burstCount(t))
	sec := 1400
	for ; !st.bursting() && sec < 1415; sec++ {
		st.at(t, sec)
	}
	assert.True(t, st.bursting(), "the lock fault gets its burst: no cooldown or rate guard was spent")
	assert.Zero(t, st.h.logged("blocked by the"))
}

func TestUnknownIncidentBurstsOnceTyped(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, rampThenLocks)
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	st.run(t, 0, 130)
	require.Len(t, st.info(t), 1)
	assert.False(t, st.bursting(), "no burst while the incident is unknown")
	st.run(t, 130, 130+detect.RetypeConfirm+1)
	for _, tc := range st.info(t) {
		require.Equal(t, "locks", tc[0])
		require.NotEqual(t, "unclear", tc[1])
	}
	assert.True(t, st.bursting(), "the typed incident asks the guards for a burst")
	assert.Contains(t, st.h.vm.last(), "scrape_interval: 2s", "with the locks collectors")
	assert.InDelta(t, 1, st.burstCount(t), 0)
}

func TestSplitIntoTypedUnclearIncidentKeepsTheBurst(t *testing.T) {
	// A connection storm (clear, bursting) turns into a lock pile-up with no lock pairs read (unclear).
	st := newStepper(t, config.ATCModeRules, func(t float64) sample.Sample {
		s := calm(t)
		if t >= 1_800_000_100 {
			my(&s).Status["Threads_connected"] = 130
		}
		if t >= 1_800_000_280 {
			my(&s).Status["Threads_running"] = 60
			my(&s).Status["Innodb_row_lock_current_waits"] = 59
		}
		return s
	})
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	st.run(t, 0, 280)
	require.True(t, st.bursting())
	st.run(t, 280, 300)
	require.Len(t, st.info(t), 2)
	assert.True(t, st.bursting(), "a typed, unclear incident takes over the burst")
	assert.Zero(t, st.h.logged("No burst for capture"))
}
