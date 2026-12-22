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

package atc

import (
	"errors"
	"math"
	"strings"
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
	"github.com/percona/pmm/agent/config"
)

// stepper drives one service second by second with a fake clock.
type stepper struct {
	h   *harness
	m   *manager
	s   *service
	src *fakeSource
	t0  time.Time
	now time.Time
}

func newStepper(t *testing.T, mode string, p pattern) *stepper {
	t.Helper()
	return newStepperOn(t, newHarness(t, mode), p)
}

// newStepperOn is newStepper on a harness the caller has set up, for example with another model.
func newStepperOn(t *testing.T, h *harness, p pattern) *stepper {
	t.Helper()
	st := &stepper{h: h, t0: time.Unix(1_800_000_000, 0)}
	st.now = st.t0
	h.d.clock = func() time.Time { return st.now }
	m := newManager(h.cfg, h.in, h.l, h.d)
	require.NoError(t, m.ensureHost(t.Context()))
	t.Cleanup(m.shutdown)
	targets, err := h.d.engines[0].Targets("db1")
	require.NoError(t, err)
	st.m, st.src = m, newSource(p)
	st.s, err = m.newService(targets[0], h.d.engines[0], st.src)
	require.NoError(t, err)
	st.setService(t)
	return st
}

// setService gives db1's series their engine, signals and identity, as the manager does when it starts a service.
func (st *stepper) setService(t *testing.T) {
	t.Helper()
	require.NoError(t, st.m.metrics.SetService("db1", st.s.eng.Name(), st.s.eng.Signals(), map[string]string{"service_name": "db1"}))
}

func (st *stepper) at(t *testing.T, sec int) {
	t.Helper()
	st.now = st.t0.Add(time.Duration(sec) * time.Second)
	st.s.step(t.Context(), st.now)
}

func (st *stepper) bursting() bool {
	return strings.Contains(st.h.vm.last(), "job_name: atc_burst")
}

func TestRulesModeBursts(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, locks(1_800_000_100, 1_800_000_200))
	for sec := 0; sec < 100; sec++ {
		st.at(t, sec)
	}
	assert.False(t, st.bursting())
	sec := 100
	for ; !st.bursting() && sec < 115; sec++ {
		st.at(t, sec)
	}
	require.True(t, st.bursting(), "burst within 15 s of the lock pile-up")
	cfg := st.h.vm.last()
	assert.Contains(t, cfg, "scrape_interval: 2s")
	assert.Contains(t, cfg, "engine_innodb_status")
	for ; st.bursting() && sec < 400; sec++ {
		st.at(t, sec)
	}
	assert.False(t, st.bursting())
	assert.InDelta(t, 261, sec, 2, "burst ends with the capture, 60 s after the last firing")
}

func TestBurstStopsAtFiveMinutes(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, func(t float64) sample.Sample {
		s := calm(t)
		if t >= 1_800_000_100 {
			my(&s).Status["Threads_connected"] = 130
		}
		return s
	})
	sec := 0
	for ; !st.bursting() && sec < 115; sec++ {
		st.at(t, sec)
	}
	require.True(t, st.bursting())
	assert.Contains(t, st.h.vm.last(), "info_schema.processlist")
	started := sec
	for ; st.bursting() && sec < 1000; sec++ {
		st.at(t, sec)
	}
	assert.InDelta(t, 300, sec-started, 2)
	open, _ := st.s.tracker.Open()
	assert.True(t, open, "the capture outlives its burst")
}

func TestShadowModeNeverBurstsFromClassifier(t *testing.T) {
	st := newStepper(t, config.ATCModeShadow, func(t float64) sample.Sample {
		s := calm(t)
		if t >= 1_800_000_300 {
			my(&s).Status["Threads_running"] = 10.5
			my(&s).Status["Innodb_row_lock_current_waits"] = 0.9
		}
		return s
	})
	classifier := false
	for sec := 0; sec < 360; sec++ {
		st.at(t, sec)
		v := st.s.view
		classifier = classifier || v.Actions["classifier"]
		assert.False(t, v.Actions["rules"], "second %d", sec)
		assert.False(t, st.bursting(), "second %d", sec)
	}
	assert.True(t, classifier, "the classifier fired in shadow")
	assert.Positive(t, st.s.view.Risk)
}

// stubDetector decides what *fire says, whatever the row.
type stubDetector struct {
	engine.Detector
	fire *bool
}

func (d stubDetector) Decide([]float64, []*float64, sample.Sample) (bool, string) {
	return *d.fire, ""
}

func TestShadowExportsAssistAction(t *testing.T) {
	st := newStepper(t, config.ATCModeShadow, func(t float64) sample.Sample { return calm(t) })
	require.NotNil(t, st.s.assist, "shadow with a valid model holds an assist detector")
	rules, assist := false, false
	st.s.det = stubDetector{Detector: st.s.det, fire: &rules}
	st.s.assist = stubDetector{Detector: st.s.assist, fire: &assist}
	// A constant score: zero weights and a bias of logit(score).
	st.s.model.Classifier.W = make([]float64, len(st.s.model.Classifier.W))
	st.s.model.Classifier.Cut = 0.6
	st.s.model.Assist.Cut = 0.7
	logit := func(p float64) float64 { return math.Log(p / (1 - p)) }

	for name, c := range map[string]struct {
		rules, assist bool
		score         float64
		want          map[string]bool
	}{
		"only the assist rules fire": {false, true, 0.1, map[string]bool{"rules": false, "assist": true, "classifier": false}},
		"score above the assist cut": {false, false, 0.8, map[string]bool{"rules": false, "assist": true, "classifier": true}},
		"score between the cuts":     {false, false, 0.65, map[string]bool{"rules": false, "assist": false, "classifier": true}},
	} {
		rules, assist = c.rules, c.assist
		st.s.model.Classifier.B = logit(c.score)
		st.at(t, 0)
		assert.Equal(t, c.want, st.s.view.Actions, name)
	}
}

func TestShadowWithoutModelHasNoAssist(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, func(t float64) sample.Sample { return calm(t) })
	assert.Nil(t, st.s.assist)
	st.at(t, 0)
	assert.NotContains(t, st.s.view.Actions, "assist")
}

func TestRecordModeOnlyRecords(t *testing.T) {
	st := newStepper(t, config.ATCModeRecord, locks(1_800_000_010, 1e12))
	for sec := 0; sec < 60; sec++ {
		st.at(t, sec)
	}
	assert.False(t, st.bursting())
	open, _ := st.s.tracker.Open()
	assert.False(t, open)
	assert.Len(t, st.s.rec.Window(0, 2e9), 60)
}

func (st *stepper) startBurst(t *testing.T) int {
	t.Helper()
	sec := 0
	for ; !st.bursting() && sec < 115; sec++ {
		st.at(t, sec)
	}
	require.True(t, st.bursting())
	return sec
}

func TestBurstStopsWhenMySQLIsDown(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, locks(1_800_000_100, 1e12))
	sec := st.startBurst(t)
	st.src.down.Store(true)
	st.at(t, sec)
	assert.False(t, st.bursting(), "the connections guard stops the burst at the next tick")
}

func TestCaptureEndsWithoutSamples(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, locks(1_800_000_100, 1e12))
	sec := st.startBurst(t)
	st.src.missing.Store(true)
	last := sec
	for ; st.bursting() && sec < last+200; sec++ {
		st.at(t, sec)
	}
	assert.InDelta(t, last+61, sec, 2, "the capture and its burst end 60 s after the last firing")
	open, _ := st.s.tracker.Open()
	assert.False(t, open)
}

func TestBurstStopsWhenVmagentMemoryIsUnreadable(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, locks(1_800_000_100, 1e12))
	sec := st.startBurst(t)
	st.h.vm.rssErr.Store(true)
	st.at(t, sec)
	assert.False(t, st.bursting())
}

func TestExitEndsOpenCapture(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, locks(1_800_000_100, 1e12))
	st.setService(t)
	sec := st.startBurst(t)
	st.at(t, sec)
	st.s.exit()
	assert.False(t, st.bursting())
	require.Len(t, gathered(t, st.m.metrics, "atc_incident_end_timestamp_seconds"), 1)
	for _, m := range gathered(t, st.m.metrics, "atc_incident_active") {
		assert.Zero(t, m.GetGauge().GetValue(), "type %s", label(m, "type"))
	}
}

const blockerDigest = "6d0f8f0c3f2a6c4c1f0b7a1e2d3c4b5a6d0f8f0c3f2a6c4c1f0b7a1e2d3c4b5a"

func TestIncidentEvidenceReachesMetrics(t *testing.T) {
	pile := locks(1_800_000_100, 1e12)
	st := newStepper(t, config.ATCModeRules, func(t float64) sample.Sample {
		s := pile(t)
		if len(my(&s).LockPairs) > 0 {
			my(&s).Sessions = []sampler.Session{{
				ID: 77, ThreadID: 1, User: "app_secret_user", Host: "10.9.9.9", Command: "Query",
				TimeS: 5, Digest: blockerDigest, DigestText: "UPDATE `t` SET `v` = ? WHERE `id` = ?",
			}}
		}
		return s
	})
	st.setService(t)
	st.startBurst(t)
	queries := gathered(t, st.m.metrics, "atc_incident_query_seconds")
	require.NotEmpty(t, queries)
	assert.Equal(t, "blocker", label(queries[0], "role"))
	assert.Equal(t, blockerDigest, label(queries[0], "digest"))
	assert.Equal(t, "UPDATE `t` SET `v` = ? WHERE `id` = ?", label(queries[0], "text"))
	signals := gathered(t, st.m.metrics, "atc_incident_signal_value")
	require.NotEmpty(t, signals)
	for _, m := range append(queries, signals...) {
		for _, l := range m.GetLabel() {
			assert.NotContains(t, l.GetValue(), "app_secret_user")
			assert.NotContains(t, l.GetValue(), "10.9.9.9")
		}
	}
}

// shortEngine is an engine whose signal list disagrees with its detector.
type shortEngine struct {
	engine.Engine
	signals []string
}

func (e shortEngine) Signals() []string {
	return e.signals
}

// badModelEngine is an engine whose model file is invalid.
type badModelEngine struct {
	engine.Engine
}

func (badModelEngine) Model() (detect.Model, error) {
	return detect.Model{}, errors.New("invalid model")
}

func TestNewServiceSurvivesInvalidModel(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	m := newManager(h.cfg, h.in, h.l, h.d)
	s, err := m.newService(scrape.Target{ServiceName: "db1"}, badModelEngine{mysql.New()}, newSource(calm))
	require.NoError(t, err)
	assert.Nil(t, s.assist)
	assert.Equal(t, "none", modelLabel(badModelEngine{mysql.New()}))
	assert.Equal(t, "round4-59ac988", modelLabel(mysql.New()))
}

func TestNewServiceRefusesMismatchedLengths(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	m := newManager(h.cfg, h.in, h.l, h.d)
	base := mysql.New()
	target := scrape.Target{ServiceName: "db1"}
	n := len(base.Signals())

	_, err := m.newService(target, shortEngine{Engine: base, signals: base.Signals()[:n-1]}, newSource(calm))
	require.Error(t, err)
	assert.Contains(t, err.Error(), "thresholds")

	_, err = m.newService(target, base, newSource(calm))
	require.NoError(t, err)
}

// kindsEngine is an engine with its own incident types and burst collectors.
type kindsEngine struct {
	engine.Engine
}

func (kindsEngine) Kinds() []scrape.Kind {
	return []scrape.Kind{scrape.LongTransaction, scrape.Locks}
}

func (kindsEngine) Burst(kind scrape.Kind) ([]string, int, bool) {
	switch kind {
	case scrape.LongTransaction:
		return []string{"a", "b"}, 2, true
	case scrape.Locks:
		return []string{"c", "a"}, 2, true
	}
	return nil, 0, false
}

func TestAllowedCollectorsFollowEngineKinds(t *testing.T) {
	assert.Equal(t, []string{"a", "b", "c"}, allowedCollectors(kindsEngine{}))
}
