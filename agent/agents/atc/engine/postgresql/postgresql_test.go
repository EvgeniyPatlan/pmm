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
	"slices"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
	"github.com/percona/pmm/agent/agents/supervisor"
)

func TestEngineIdentity(t *testing.T) {
	e := New()
	assert.Equal(t, "postgresql", e.Name())
	assert.Equal(t, signals, e.Signals())
	assert.Equal(t, kinds, e.Kinds())
	assert.Equal(t, defaultRules, e.Rules())
}

func TestPostgreSQLModelLoads(t *testing.T) {
	model, err := New().Model()
	require.NoError(t, err)
	assert.Equal(t, "postgresql", model.Engine)
	assert.Equal(t, "pg1-d037f0d", model.Version)
	assert.Equal(t, signals, model.Signals)
	assert.Len(t, model.Classifier.W, 15)
	assert.False(t, model.AssistApproved)
}

func TestSignalsAndKindsAreCopies(t *testing.T) {
	e := New()
	e.Signals()[0] = "changed"
	e.Kinds()[0] = "changed"
	assert.Equal(t, "active", signals[0])
	assert.Equal(t, scrape.Locks, kinds[0])
}

func TestCredentialReadsPostgresDSN(t *testing.T) {
	in := supervisor.ATCInputs{
		MyCnf:       map[string]string{"a": "cnf"},
		PostgresDSN: map[string]string{"b": "postgres://pmm@127.0.0.1:5432/postgres?sslmode=disable"},
	}
	cred, ok := New().Credential(in, "b")
	assert.True(t, ok)
	assert.Equal(t, in.PostgresDSN["b"], cred)
	_, ok = New().Credential(in, "a")
	assert.False(t, ok)
}

func TestNewSourceRefusesRemoteHost(t *testing.T) {
	src, err := New().NewSource("postgres://pmm:s3cret@10.0.0.5:5432/postgres?sslmode=disable", nil)
	assert.Nil(t, src)
	require.Error(t, err)
	assert.Contains(t, err.Error(), "not a local host")
	assert.NotContains(t, err.Error(), "s3cret")
}

func TestNewSourceAcceptsLocalHost(t *testing.T) {
	src, err := New().NewSource("postgres://pmm:s3cret@127.0.0.1:5432/postgres?sslmode=disable", nil)
	require.NoError(t, err)
	require.NotNil(t, src)
	src.Close()
}

func TestBurstFirstCollector(t *testing.T) {
	e := New()
	for _, k := range e.Kinds() {
		collectors, interval, ok := e.Burst(k)
		require.True(t, ok, k)
		require.NotEmpty(t, collectors, k)
		assert.Equal(t, "postgres", collectors[0], k)
		assert.GreaterOrEqual(t, interval, 2, k)
	}
	collectors, interval, ok := e.Burst("no such kind")
	assert.Nil(t, collectors)
	assert.Zero(t, interval)
	assert.False(t, ok)
}

func TestBurstReturnsACopy(t *testing.T) {
	c, _, _ := New().Burst(scrape.Locks)
	c[0] = "changed"
	again, _, _ := New().Burst(scrape.Locks)
	assert.Equal(t, "postgres", again[0])
}

func TestDetectorEmptySample(t *testing.T) {
	e := New()
	d := e.NewDetector(e.Rules())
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

func TestDetectorThresholds(t *testing.T) {
	e := New()
	assert.Equal(t, []float64{4, 2, 2, 0, 0, 0, 0, 0, 4, 0, 4}, e.NewDetector(e.Rules()).Thresholds())
}

func TestDetectorReadings(t *testing.T) {
	d := New().NewDetector(defaultRules)
	s := sample.Sample{Time: 10, DB: &sampler.Readings{
		Activity: &sampler.Activity{Active: 5, Total: 20, LockWaiters: 3},
		MeanMs:   new(12.5),
		Statements: []sampler.Statement{
			{QueryID: "q1", SecondsDelta: new(1.5)},
			{QueryID: "q2", SecondsDelta: new(0.25)},
			{QueryID: "q3"},
		},
	}}
	assert.Equal(t, 3, d.BlockedSessions(s))
	assert.Equal(t, map[string]float64{"q1": 1.5, "q2": 0.25}, d.DigestSeconds(s))
	p50, p99 := d.Latency(s)
	assert.Nil(t, p50)
	assert.Nil(t, p99)
	raw, shown := d.Values(s)
	assert.InDelta(t, 12.5, *raw[signalIndex("query_mean_ms")], 1e-9)
	assert.InDelta(t, 5.0, *shown[signalIndex("active")], 1e-9)
}

func TestDetectorCarriesMeanPerDetector(t *testing.T) {
	e := New()
	a, b := e.NewDetector(e.Rules()), e.NewDetector(e.Rules())
	withMean := sample.Sample{Time: 1, DB: &sampler.Readings{Activity: &sampler.Activity{}, MeanMs: new(7.0)}}
	noMean := sample.Sample{Time: 2, DB: &sampler.Readings{Activity: &sampler.Activity{}}}
	_, _ = a.Values(withMean)
	rawA, shownA := a.Values(noMean)
	_, shownB := b.Values(noMean)
	i := signalIndex("query_mean_ms")
	assert.Nil(t, rawA[i])
	require.NotNil(t, shownA[i])
	assert.InDelta(t, 7.0, *shownA[i], 1e-9)
	assert.Nil(t, shownB[i])
}

func TestBurstJobsRender(t *testing.T) {
	e := New()
	ts, err := e.Targets(fixture(t))
	require.NoError(t, err)
	require.Len(t, ts, 1)
	var allowed []string
	for _, k := range e.Kinds() {
		c, _, _ := e.Burst(k)
		for _, x := range c {
			if !slices.Contains(allowed, x) {
				allowed = append(allowed, x)
			}
		}
	}
	for _, k := range e.Kinds() {
		c, interval, _ := e.Burst(k)
		text, err := scrape.RenderConfig(&scrape.Job{Target: ts[0], Kind: k, Collectors: c, IntervalS: interval, Allowed: allowed}, scrape.SelfJob{Address: "127.0.0.1:1"})
		require.NoError(t, err, k)
		assert.Contains(t, text, "- postgres\n", k)
	}
}
