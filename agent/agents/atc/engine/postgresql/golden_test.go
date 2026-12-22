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
	"compress/gzip"
	"encoding/json"
	"os"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/detect"
)

type pg1Row struct {
	gatesRow

	Ratios          []float64 `json:"ratios"`
	ClassifierScore float64   `json:"classifier_score"`
	AssistRulesOnly bool      `json:"assist_rules_only"`
}

type pg1Golden struct {
	Signals []string `json:"signals"`
	Params  struct {
		Assist     gatesParams `json:"assist"`
		Classifier struct {
			W []float64 `json:"w"`
			B float64   `json:"b"`
		} `json:"classifier"`
	} `json:"params"`
	Rows []pg1Row `json:"rows"`
}

func loadPG1Golden(t *testing.T) pg1Golden {
	t.Helper()
	f, err := os.Open("testdata/golden-pg1.json.gz")
	require.NoError(t, err)
	t.Cleanup(func() { _ = f.Close() })
	zr, err := gzip.NewReader(f)
	require.NoError(t, err)
	var g pg1Golden
	require.NoError(t, json.NewDecoder(zr).Decode(&g))
	require.Len(t, g.Rows, 900)
	return g
}

type pg1Out struct {
	x         []float64
	score     float64
	rulesOnly bool
	assist    bool
}

// pg1Model loads the embedded model and requires it to be the one the golden file was computed with.
func pg1Model(t *testing.T, g pg1Golden) detect.Model {
	t.Helper()
	model, err := New().Model()
	require.NoError(t, err)
	require.Equal(t, g.Params.Classifier.W, model.Classifier.W)
	require.InDelta(t, g.Params.Classifier.B, model.Classifier.B, 0)
	assist := g.Params.Assist
	require.InDelta(t, assist.Scale, model.Assist.Scale, 0)
	require.Equal(t, assist.Hold, model.Assist.Hold)
	require.Equal(t, assist.Confirm, defaultRules.Confirm)
	return model
}

func replayPG1(t *testing.T, g pg1Golden) []pg1Out {
	t.Helper()
	model := pg1Model(t, g)
	n := len(signals)
	normals, feats := detect.NewNormals(n), detect.NewFeatures(n)
	assist := newRules(g.Params.Assist.rules())
	out := make([]pg1Out, 0, len(g.Rows))
	for _, row := range g.Rows {
		x := feats.Row(row.T, normals.Ratios(row.T, row.Values), false, goldenSinceChangeS)
		smp := gatesSample(row.gatesRow)
		rulesOnly, _ := assist.decide(x, row.Values, smp)
		score := model.Classifier.Score(x)
		out = append(out, pg1Out{
			x: x, score: score, rulesOnly: rulesOnly,
			assist: rulesOnly || score > model.Assist.Cut,
		})
	}
	return out
}

func TestGoldenPGSignals(t *testing.T) {
	assert.Equal(t, loadPG1Golden(t).Signals, New().Signals())
}

func TestGoldenPGRatios(t *testing.T) {
	g := loadPG1Golden(t)
	for k, o := range replayPG1(t, g) {
		require.Len(t, g.Rows[k].Ratios, len(signals), "row %d", k)
		for i, want := range g.Rows[k].Ratios {
			require.InDelta(t, want, o.x[i], 1e-9, "row %d ratio %d", k, i)
		}
		for i, want := range g.Rows[k].X {
			require.InDelta(t, want, o.x[i], 1e-9, "row %d column %d", k, i)
		}
	}
}

func TestGoldenPGClassifier(t *testing.T) {
	g := loadPG1Golden(t)
	byClassifier := 0
	for k, o := range replayPG1(t, g) {
		require.InDelta(t, g.Rows[k].ClassifierScore, o.score, 1e-9, "row %d", k)
		require.Equal(t, g.Rows[k].AssistRulesOnly, o.rulesOnly, "row %d", k)
		require.Equal(t, g.Rows[k].Assist, o.assist, "row %d", k)
		if o.assist && !o.rulesOnly {
			byClassifier++
		}
	}
	assert.Positive(t, byClassifier, "the classifier decides rows the rules do not")
}
