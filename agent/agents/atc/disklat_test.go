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
	"github.com/percona/pmm/agent/agents/atc/sampler"
	"github.com/percona/pmm/agent/config"
)

// slowDisk is the 2026-12-11 lab episode with its cause: p99 from 25 ms to 150 ms for two minutes from p99From,
// disk writes from 0.5 ms to 5 ms for two minutes from diskFrom, read every 5 s; disk busy stays at 0.85.
func slowDisk(p99From, diskFrom float64) pattern {
	slow := slowCommits(p99From)
	return func(t float64) sampler.Sample {
		s := slow(t)
		if int64(t)%5 != 0 {
			return s
		}
		s.Host = &sampler.Host{DiskBusy: new(0.85), DiskWriteLatencyMs: new(0.5)}
		if t >= diskFrom && t < diskFrom+120 {
			s.Host.DiskWriteLatencyMs = new(5.0)
		}
		return s
	}
}

// diskWriteSignal returns the one disk write latency series of the named metric.
func diskWriteSignal(t *testing.T, st *stepper, name string) float64 {
	t.Helper()
	var out []float64
	for _, m := range gathered(t, st.m.metrics, name) {
		if label(m, "signal") == detect.DiskWriteSignal {
			out = append(out, m.GetGauge().GetValue())
		}
	}
	require.Len(t, out, 1)
	return out[0]
}

func TestSlowDiskWritesOpenDiskIncident(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, slowDisk(1_800_000_100, 1_800_000_100))
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	assert.True(t, st.opens(t, 0, 200))
	info := st.info(t)
	require.Len(t, info, 1)
	assert.Equal(t, [2]string{"disk", "clear"}, info["db1-1800000109"], "slow writes type the p99 rise")
	assert.Equal(t, "slow_disk_writes", label(gathered(t, st.m.metrics, "atc_incident_info")[0], "cause"))
	assert.InDelta(t, 10, diskWriteSignal(t, st, "atc_incident_signal_value"), 1e-9, "5 ms against a 0.5 ms normal")
	assert.InDelta(t, 10, diskWriteSignal(t, st, "atc_signal_value"), 1e-9, "the service view shows the slow writes")
	assert.True(t, st.bursting(), "a typed incident gets a burst")
	assert.Contains(t, st.h.vm.last(), "scrape_interval: 2s", "with the disk collectors")
	assert.InDelta(t, 1, st.burstCount(t), 0)
	assert.Zero(t, st.h.logged("No burst for capture"))
}

func TestUnknownIncidentTypedDiskWhenWritesSlowDown(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, slowDisk(1_800_000_100, 1_800_000_140))
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	st.run(t, 0, 140)
	require.Equal(t, map[string][2]string{"db1-1800000109": {"unknown", "unclear"}}, st.info(t))
	assert.False(t, st.bursting())
	st.run(t, 140, 140+detect.RetypeConfirm+1)
	info := st.info(t)
	require.Len(t, info, 1, "the unknown incident is relabelled in place")
	assert.Equal(t, [2]string{"disk", "clear"}, info["db1-1800000109"])
	assert.Equal(t, "slow_disk_writes", label(gathered(t, st.m.metrics, "atc_incident_info")[0], "cause"))
	assert.InDelta(t, 10, diskWriteSignal(t, st, "atc_incident_signal_value"), 1e-9, "the relabelled incident shows the slow writes")
	assert.True(t, st.bursting(), "the typed incident asks the guards for a burst")
	assert.InDelta(t, 1, st.burstCount(t), 0)
}

func TestFastDiskWritesLeaveTheIncidentUnknown(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, slowDisk(1_800_000_100, 1e12))
	st.m.metrics.SetService("db1", map[string]string{"service_name": "db1"})
	assert.True(t, st.opens(t, 0, 200))
	assert.Equal(t, map[string][2]string{"db1-1800000109": {"unknown", "unclear"}}, st.info(t),
		"disk busy at 0.85 and writes at their normal explain nothing")
	assert.False(t, st.bursting())
}
