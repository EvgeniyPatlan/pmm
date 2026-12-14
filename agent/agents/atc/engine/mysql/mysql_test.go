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

package mysql

import (
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

func ones(n int) []float64 {
	out := make([]float64, n)
	for i := range out {
		out[i] = 1
	}
	return out
}

func TestDetectorEmptySample(t *testing.T) {
	e := New()
	d := e.NewDetector()
	n := len(e.Signals())
	require.Equal(t, 11, n)
	require.NotPanics(t, func() {
		raw, shown := d.Values(sample.Sample{})
		assert.Equal(t, make([]*float64, n), raw)
		assert.Equal(t, make([]*float64, n), shown)
		x := detect.NewFeatures(n).Row(0, ones(n), false, 600)
		fire, hard := d.Decide(x, shown, sample.Sample{})
		assert.False(t, fire)
		assert.Empty(t, hard)
		assert.Equal(t, scrape.Unknown, d.TypeOf(sample.Sample{}, ones(n), detect.DiskWrite{}))
		p50, p99 := d.Latency(sample.Sample{})
		assert.Nil(t, p50)
		assert.Nil(t, p99)
		assert.Zero(t, d.BlockedSessions(sample.Sample{}))
		assert.Empty(t, d.DigestSeconds(sample.Sample{}))
	})
}

const otherEnginesConfig = `scrape_configs:
  - job_name: mysqld_exporter_a_hr
    basic_auth:
      username: pmm
      password: secret
    static_configs:
      - targets: ["127.0.0.1:42002"]
        labels: {agent_id: a, agent_type: mysqld_exporter, service_name: db1}
  - job_name: postgres_exporter_b_hr
    static_configs:
      - targets: ["127.0.0.1:42003"]
        labels: {agent_id: b, agent_type: postgres_exporter, service_name: pg1}
  - job_name: valkey_exporter_c_hr
    basic_auth:
      username: pmm
      password: secret
    static_configs:
      - targets: ["127.0.0.1:42004"]
        labels: {agent_id: c, agent_type: valkey_exporter, service_name: vk1}
`

func TestTargetsIgnoreOtherEngines(t *testing.T) {
	targets, err := New().Targets(otherEnginesConfig)
	require.NoError(t, err)
	require.Len(t, targets, 1)
	assert.Equal(t, "a", targets[0].AgentID)
	assert.Equal(t, "db1", targets[0].ServiceName)
	assert.Equal(t, "127.0.0.1:42002", targets[0].Address)
}

func TestBurstUnknownKind(t *testing.T) {
	collectors, interval, ok := New().Burst("no such kind")
	assert.Nil(t, collectors)
	assert.Zero(t, interval)
	assert.False(t, ok)

	collectors, interval, ok = New().Burst(scrape.Locks)
	assert.True(t, ok)
	assert.Equal(t, 2, interval)
	assert.Equal(t, "global_status", collectors[0])
}

func TestEngineIdentity(t *testing.T) {
	e := New()
	assert.Equal(t, "mysql", e.Name())
	assert.Equal(t, "round3-cba454d", e.ModelVersion())
	assert.Equal(t, []float64{4, 2, 2, 0, 0, 0, 0, 0, 0, 4, 4}, e.NewDetector().Thresholds())
}
