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
	"math"
	"slices"
	"strings"
	"testing"

	"github.com/sirupsen/logrus"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/config"
)

const assistCut = 0.7

// modelEngine is the MySQL engine with the model and the model error the test gives it; it records the detector parameters it is asked for.
type modelEngine struct {
	engine.Engine
	model detect.Model
	err   error
	built *[]detect.RuleParams
}

func (e modelEngine) Model() (detect.Model, error) { return e.model, e.err }

func (e modelEngine) NewDetector(p detect.RuleParams) engine.Detector {
	*e.built = append(*e.built, p)
	return e.Engine.NewDetector(p)
}

// hardStub decides what *fire says and reports the hard limit *hard.
type hardStub struct {
	engine.Detector
	fire *bool
	hard *string
}

func (d hardStub) Decide([]float64, []*float64, sample.Sample) (bool, string) {
	return *d.fire, *d.hard
}

func logit(p float64) float64 { return math.Log(p / (1 - p)) }

// assistRig is a service whose rules, assist rules and model score the test sets by hand.
type assistRig struct {
	*stepper
	assist, rules *bool
	hard          *string
	built         *[]detect.RuleParams
}

// newAssistRig runs configured mode on the shipped MySQL model, approved for assist when approved says so, with a constant score.
func newAssistRig(t *testing.T, configured string, approved bool, p pattern) assistRig {
	t.Helper()
	model, err := mysql.New().Model()
	require.NoError(t, err)
	model.AssistApproved = approved
	model.Assist.Cut = assistCut
	// Distinct values, so a test sees a swapped scale and hold whatever the shipped model holds.
	model.Assist.Scale, model.Assist.Hold = 1.5, 3
	built := new([]detect.RuleParams)
	h := newHarness(t, configured)
	h.d.engines[0] = testEngine{Engine: modelEngine{Engine: mysql.New(), model: model, built: built}, h: h}
	r := assistRig{stepper: newStepperOn(t, h, p), assist: new(bool), rules: new(bool), hard: new(string), built: built}
	r.s.det = stubDetector{Detector: r.s.det, fire: r.rules}
	if r.s.assist != nil {
		r.s.assist = stubDetector{Detector: r.s.assist, fire: r.assist}
	}
	r.s.model.Classifier.W = make([]float64, len(r.s.model.Classifier.W))
	r.score(0.1)
	return r
}

func (r assistRig) score(p float64) { r.s.model.Classifier.B = logit(p) }

func (r assistRig) triggers(t *testing.T) map[string]string {
	t.Helper()
	got := make(map[string]string)
	for _, m := range gathered(t, r.m.metrics, "atc_incident_info") {
		got[label(m, "id")] = label(m, "trigger")
	}
	return got
}

func TestAssistModelStartsCapture(t *testing.T) {
	first, second := locks(1_800_000_030, 1_800_000_060), locks(1_800_000_400, 1_800_000_460)
	r := newAssistRig(t, config.ATCModeAssist, true, func(t float64) sample.Sample {
		if t < 1_800_000_200 {
			return first(t)
		}
		return second(t)
	})
	r.run(t, 0, 30)
	require.Nil(t, r.s.capture)
	r.score(0.9)
	r.run(t, 30, 32)
	require.NotNil(t, r.s.capture, "a score above the assist cut starts a capture with no rule firing")
	assert.Equal(t, "model", r.s.capture.Trigger)
	assert.Equal(t, "model", r.s.capture.Reason)
	assert.True(t, r.bursting())
	r.score(0.1)
	r.run(t, 32, 400)
	require.Nil(t, r.s.capture)
	require.False(t, r.bursting())

	r.score(0.9)
	r.run(t, 400, 402)
	require.NotNil(t, r.s.capture, "the second capture opens")
	assert.Equal(t, "model", r.s.capture.Trigger)
	assert.False(t, r.bursting(), "the cooldown guard still refuses its burst")
	assert.Positive(t, r.h.logged("blocked by the cooldown guard"))
	assert.Equal(t, []string{"model", "model"}, sortedValues(r.triggers(t)))
}

func sortedValues(m map[string]string) []string {
	var out []string
	for _, v := range m {
		out = append(out, v)
	}
	slices.Sort(out)
	return out
}

func TestAssistRulesStartCapture(t *testing.T) {
	for name, c := range map[string]struct {
		score float64
		want  string
	}{
		"rules only": {0.1, "rules"},
		"both":       {0.9, "both"},
	} {
		t.Run(name, func(t *testing.T) {
			r := newAssistRig(t, config.ATCModeAssist, true, locks(1_800_000_030, 1_800_000_500))
			r.run(t, 0, 30)
			*r.assist = true
			r.score(c.score)
			r.run(t, 30, 32)
			require.NotNil(t, r.s.capture)
			assert.Equal(t, c.want, r.s.capture.Trigger)
			assert.Equal(t, "rules", r.s.capture.Reason, "the reason names the model only when the model alone started it, or a hard limit")
			assert.Equal(t, []string{c.want}, sortedValues(r.triggers(t)))
		})
	}
}

func TestAssistIgnoresModelInWarmup(t *testing.T) {
	r := newAssistRig(t, config.ATCModeAssist, true, locks(1_800_000_030, 1_800_000_500))
	r.m.d.warmup = defaultDeps().warmup
	r.s.assist = hardStub{Detector: r.s.assist, fire: r.assist, hard: r.hard}
	r.score(0.95)
	*r.assist = true
	for sec := 0; sec < 600; sec++ {
		r.at(t, sec)
		require.Nil(t, r.s.capture, "second %d", sec)
		assert.False(t, r.s.view.Actions["assist"], "the exported action follows the driver at second %d", sec)
	}
	assert.Greater(t, r.s.view.Risk, assistCut)

	*r.hard = "connections"
	r.at(t, 600)
	require.NotNil(t, r.s.capture, "a hard limit still starts a capture")
	assert.True(t, r.s.view.Actions["assist"])
	assert.Equal(t, "rules", r.s.capture.Trigger)
	assert.Equal(t, "hard limit: connections", r.s.capture.Reason)
}

func TestAssistExportsAssistThresholds(t *testing.T) {
	for mode, assisting := range map[string]bool{config.ATCModeAssist: true, config.ATCModeShadow: false} {
		t.Run(mode, func(t *testing.T) {
			r := newAssistRig(t, mode, true, func(t float64) sample.Sample { return calm(t) })
			rules, assist := r.s.det.Thresholds(), r.s.assist.Thresholds()
			require.NotEqual(t, rules, assist)
			r.at(t, 0)
			want := rules
			if assisting {
				want = assist
			}
			assert.Equal(t, want, r.s.view.Thresholds)
		})
	}
}

func TestAssistKeepsStandaloneRulesAction(t *testing.T) {
	r := newAssistRig(t, config.ATCModeAssist, true, func(t float64) sample.Sample { return calm(t) })
	*r.rules = true
	r.at(t, 0)
	assert.True(t, r.s.view.Actions["rules"])
	assert.False(t, r.s.view.Actions["assist"])
	assert.Nil(t, r.s.capture, "the stand-alone rules do not drive assist captures")
}

func TestAssistExportsRisk(t *testing.T) {
	r := newAssistRig(t, config.ATCModeAssist, true, func(t float64) sample.Sample { return calm(t) })
	r.score(0.4)
	r.at(t, 0)
	assert.InDelta(t, 0.4, r.s.view.Risk, 1e-9)
	assert.False(t, r.s.view.Actions["assist"])
	assert.NotContains(t, r.s.view.Actions, "classifier", "assist exports no shadow classifier action")
}

func TestAssistUnapprovedRunsShadow(t *testing.T) {
	r := newAssistRig(t, config.ATCModeAssist, false, locks(1_800_000_030, 1_800_000_500))
	r.score(0.95)
	r.run(t, 0, 100)
	assert.Nil(t, r.s.capture, "a model that is not approved starts no capture")
	assert.True(t, r.s.view.Actions["assist"], "the assist action is still exported")
	modes := gathered(t, r.m.metrics, "atc_mode")
	require.Len(t, modes, 1)
	assert.Equal(t, "shadow", label(modes[0], "mode"))
	assert.InDelta(t, 1, modes[0].GetGauge().GetValue(), 0)
	warns := 0
	for _, e := range r.h.hook.AllEntries() {
		if e.Level == logrus.WarnLevel && strings.Contains(e.Message, "not approved") {
			warns++
		}
	}
	assert.Equal(t, 1, warns)
}

func TestAssistBuildsDetectorsFromTheModel(t *testing.T) {
	r := newAssistRig(t, config.ATCModeAssist, true, func(t float64) sample.Sample { return calm(t) })
	rules := r.s.eng.Rules()
	want := detect.RuleParams{Scale: r.s.model.Assist.Scale, Hold: r.s.model.Assist.Hold, Confirm: rules.Confirm}
	require.NotEqual(t, float64(want.Hold), want.Scale)
	assert.Equal(t, []detect.RuleParams{rules, want}, *r.built)
}

func TestShadowWithInvalidModelHasNoAssist(t *testing.T) {
	h := newHarness(t, config.ATCModeShadow)
	h.d.engines[0] = testEngine{Engine: badModelEngine{mysql.New()}, h: h}
	st := newStepperOn(t, h, func(t float64) sample.Sample { return calm(t) })
	assert.Nil(t, st.s.assist)
	st.at(t, 0)
	assert.NotContains(t, st.s.view.Actions, "assist")
	assert.NotContains(t, st.s.view.Actions, "classifier")
	assert.Equal(t, config.ATCModeRules, st.s.view.Mode)
	assert.Positive(t, st.h.logged("invalid model"))
}
