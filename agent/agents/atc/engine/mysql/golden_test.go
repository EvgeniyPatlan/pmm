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
	"compress/gzip"
	"encoding/json"
	"os"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/detect"
)

const goldenSinceChangeS = 600.0

type goldenRow struct {
	T               float64    `json:"t"`
	Missing         bool       `json:"missing"`
	Values          []*float64 `json:"values"`
	Ratios          []float64  `json:"ratios"`
	X               []float64  `json:"x"`
	Rules           bool       `json:"rules"`
	ClassifierScore float64    `json:"classifier_score"`
	RulesClassifier bool       `json:"rules_classifier"`
}

type golden struct {
	Signals []string `json:"signals"`
	Params  struct {
		RulesClassifier struct {
			Scale float64 `json:"scale"`
			Hold  int     `json:"hold"`
			Cut   float64 `json:"cut"`
		} `json:"rules_classifier"`
	} `json:"params"`
	Rows []goldenRow `json:"rows"`
}

func loadGolden(t *testing.T) golden {
	t.Helper()
	f, err := os.Open("testdata/golden-round3.json.gz")
	require.NoError(t, err)
	t.Cleanup(func() { _ = f.Close() })
	zr, err := gzip.NewReader(f)
	require.NoError(t, err)
	var g golden
	require.NoError(t, json.NewDecoder(zr).Decode(&g))
	require.Len(t, g.Rows, 3600)
	return g
}

type goldenOut struct {
	x     []float64
	rules bool
	score float64
	rc    bool
}

func replayGolden(t *testing.T, g golden) []goldenOut {
	t.Helper()
	e := New()
	n := len(e.Signals())
	normals, feats := detect.NewNormals(n), detect.NewFeatures(n)
	rules := detect.NewRatioRules(ruleSigns, round3Rules)
	rcRules := detect.NewRatioRules(ruleSigns, detect.RuleParams{Scale: g.Params.RulesClassifier.Scale, Hold: g.Params.RulesClassifier.Hold, Confirm: 10})
	model, err := e.Model()
	require.NoError(t, err)
	clf := model.Classifier
	out := make([]goldenOut, 0, len(g.Rows))
	for _, row := range g.Rows {
		x := feats.Row(row.T, normals.Ratios(row.T, row.Values), false, goldenSinceChangeS)
		score := clf.Score(x)
		rc := rcRules.Fire(x)
		out = append(out, goldenOut{x: x, rules: rules.Fire(x), score: score, rc: rc || score > g.Params.RulesClassifier.Cut})
	}
	return out
}

func TestGoldenSignals(t *testing.T) {
	assert.Equal(t, loadGolden(t).Signals, New().Signals())
}

func TestGoldenRatios(t *testing.T) {
	g := loadGolden(t)
	for k, o := range replayGolden(t, g) {
		for i, want := range g.Rows[k].X {
			require.InDelta(t, want, o.x[i], 1e-9, "row %d column %d", k, i)
		}
	}
}

func TestGoldenRules(t *testing.T) {
	g := loadGolden(t)
	fired := 0
	for k, o := range replayGolden(t, g) {
		require.Equal(t, g.Rows[k].Rules, o.rules, "row %d", k)
		require.Equal(t, g.Rows[k].RulesClassifier, o.rc, "row %d", k)
		if o.rules {
			fired++
		}
	}
	assert.Positive(t, fired)
}

func TestGoldenClassifier(t *testing.T) {
	g := loadGolden(t)
	for k, o := range replayGolden(t, g) {
		require.InDelta(t, g.Rows[k].ClassifierScore, o.score, 1e-9, "row %d", k)
	}
	model, err := New().Model()
	require.NoError(t, err)
	assert.Equal(t, 0.635, model.Classifier.Cut)
}
