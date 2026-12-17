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
	"slices"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// The gate overlay of trace_test.go goldenSamples, which the lab export (nvr.golden --gates) applies too.
const (
	gatesMaxConns       = 151
	gatesDiskBusy       = 0.2
	gatesConnFrom       = 100
	gatesConnTo         = 104
	gatesConnMax        = 15
	gatesDiskFrom       = 2716
	gatesDiskTo         = 2733
	gatesDiskWindowBusy = 0.95
)

type gatesRow struct {
	T          float64    `json:"t"`
	Missing    bool       `json:"missing"`
	Values     []*float64 `json:"values"`
	X          []float64  `json:"x"`
	GatedRules bool       `json:"gated_rules"`
	Hard       string     `json:"hard"`
	Assist     bool       `json:"assist"`
}

type gatesParams struct {
	Scale   float64 `json:"scale"`
	Hold    int     `json:"hold"`
	Confirm int     `json:"confirm"`
	Cut     float64 `json:"cut"`
}

type gatesGolden struct {
	Signals []string `json:"signals"`
	Params  struct {
		Rules      gatesParams `json:"rules"`
		Assist     gatesParams `json:"assist"`
		Classifier struct {
			W []float64 `json:"w"`
			B float64   `json:"b"`
		} `json:"classifier"`
	} `json:"params"`
	Rows []gatesRow `json:"rows"`
}

func loadGatesGolden(t *testing.T) gatesGolden {
	t.Helper()
	f, err := os.Open("testdata/golden-gates.json.gz")
	require.NoError(t, err)
	t.Cleanup(func() { _ = f.Close() })
	zr, err := gzip.NewReader(f)
	require.NoError(t, err)
	var g gatesGolden
	require.NoError(t, json.NewDecoder(zr).Decode(&g))
	require.Len(t, g.Rows, 3600)
	return g
}

// gatesSample builds row k's sample the way trace_test.go goldenSamples does.
func gatesSample(k int, row gatesRow) sample.Sample {
	smp := sample.Sample{Time: row.T}
	if row.Missing {
		return smp
	}
	db := &sampler.Status{Status: make(map[string]float64), Rates: make(map[string]*float64)}
	smp.Mode, smp.DB = sampler.ModeNormal, db
	smp.Host = &sample.Host{DiskBusy: new(float64(gatesDiskBusy))}
	smp.MaxConnections = gatesMaxConns
	if k >= gatesDiskFrom && k <= gatesDiskTo {
		smp.Host = &sample.Host{DiskBusy: new(float64(gatesDiskWindowBusy))}
	}
	if k >= gatesConnFrom && k <= gatesConnTo {
		smp.MaxConnections = gatesConnMax
	}
	for i, name := range signals {
		v := row.Values[i]
		switch {
		case name == "p99_ms":
			if v != nil {
				db.P99 = new(*v / 1000)
			}
		case slices.Contains(gauges, name):
			if v != nil {
				db.Status[name] = *v
			}
		default:
			db.Status[name] = 0
			db.Rates[name] = v
		}
	}
	return smp
}

func TestGoldenGates(t *testing.T) {
	g := loadGatesGolden(t)
	require.Equal(t, signals, g.Signals)
	require.Equal(t, round3Rules, detect.RuleParams{Scale: g.Params.Rules.Scale, Hold: g.Params.Rules.Hold, Confirm: g.Params.Rules.Confirm})
	require.Equal(t, round3Rules.Confirm, g.Params.Assist.Confirm)
	assistParams := detect.RuleParams{Scale: g.Params.Assist.Scale, Hold: g.Params.Assist.Hold, Confirm: g.Params.Assist.Confirm}
	require.NotEqual(t, round3Rules, assistParams)

	n := len(signals)
	normals, feats := detect.NewNormals(n), detect.NewFeatures(n)
	shipped, assist := newRules(round3Rules), newRules(assistParams)
	clf := detect.Classifier{W: g.Params.Classifier.W, B: g.Params.Classifier.B, Cut: g.Params.Assist.Cut}
	hards := make(map[string]int)
	plans := 0
	for k, row := range g.Rows {
		x := feats.Row(row.T, normals.Ratios(row.T, row.Values), false, goldenSinceChangeS)
		for i, want := range row.X {
			require.InDelta(t, want, x[i], 1e-9, "row %d column %d", k, i)
		}
		smp := gatesSample(k, row)
		fire, hard := shipped.decide(x, row.Values, smp)
		require.Equal(t, row.GatedRules, fire, "row %d", k)
		require.Equal(t, row.Hard, hard, "row %d", k)
		assistFire, assistHard := assist.decide(x, row.Values, smp)
		require.Equal(t, row.Assist, assistFire || clf.Fires(x), "row %d", k)
		require.Equal(t, row.Hard, assistHard, "row %d", k)
		hards[hard]++
		if shipped.plan >= planHoldS {
			plans++
		}
	}
	assert.Positive(t, hards[HardConnections])
	assert.Positive(t, hards[HardDisk])
	assert.Positive(t, plans)
}
