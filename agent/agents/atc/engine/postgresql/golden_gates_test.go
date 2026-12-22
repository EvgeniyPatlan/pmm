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
	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// goldenSinceChangeS is the idle capture state of the lab's rows (nvr.detect.IDLE_STATE).
const goldenSinceChangeS = 600.0

type gatesRow struct {
	T              float64    `json:"t"`
	Missing        bool       `json:"missing"`
	Values         []*float64 `json:"values"`
	X              []float64  `json:"x"`
	ClientBackends *int       `json:"client_backends"`
	MaxConnections *int       `json:"max_connections"`
	Reserved       *int       `json:"reserved"`
	DiskBusy       *float64   `json:"disk_busy"`
	GatedRules     bool       `json:"gated_rules"`
	Hard           string     `json:"hard"`
	Assist         bool       `json:"assist"`
}

type gatesParams struct {
	Scale   float64 `json:"scale"`
	Hold    int     `json:"hold"`
	Confirm int     `json:"confirm"`
}

func (p gatesParams) rules() detect.RuleParams {
	return detect.RuleParams{Scale: p.Scale, Hold: p.Hold, Confirm: p.Confirm}
}

type gatesGolden struct {
	Signals []string `json:"signals"`
	Params  struct {
		Rules  gatesParams `json:"rules"`
		Assist gatesParams `json:"assist"`
	} `json:"params"`
	Rows []gatesRow `json:"rows"`
}

func loadGatesGolden(t *testing.T) gatesGolden {
	t.Helper()
	f, err := os.Open("testdata/golden-pg-gates.json.gz")
	require.NoError(t, err)
	t.Cleanup(func() { _ = f.Close() })
	zr, err := gzip.NewReader(f)
	require.NoError(t, err)
	var g gatesGolden
	require.NoError(t, json.NewDecoder(zr).Decode(&g))
	require.Len(t, g.Rows, 900)
	return g
}

func intOf(v *float64) int {
	if v == nil {
		return 0
	}
	return int(*v)
}

// gatesSample builds the sample of a row: activity when the row has client backends, settings when both
// connection limits are known, as the lab's recorder row reads them.
func gatesSample(row gatesRow) sample.Sample {
	smp := sample.Sample{Time: row.T}
	if row.Missing {
		return smp
	}
	v := row.Values
	db := &sampler.Readings{Rates: make(map[string]*float64), MeanMs: v[signalIndex("query_mean_ms")]}
	smp.DB = db
	if row.DiskBusy != nil {
		smp.Host = &sample.Host{DiskBusy: new(*row.DiskBusy)}
	}
	if row.MaxConnections != nil && row.Reserved != nil {
		db.Settings = &sampler.Settings{MaxConnections: *row.MaxConnections, Reserved: *row.Reserved}
	}
	if row.ClientBackends != nil {
		db.Activity = &sampler.Activity{
			Active:         intOf(v[signalIndex("active")]),
			Total:          intOf(v[signalIndex("connections")]),
			LockWaiters:    intOf(v[signalIndex("lock_waiters")]),
			IdleInXact:     intOf(v[signalIndex("idle_in_xact")]),
			OldestXactAgeS: v[signalIndex("oldest_xact_age_s")],
			ClientBackends: *row.ClientBackends,
		}
	}
	for name, key := range rateKeys {
		db.Rates[key] = v[signalIndex(name)]
	}
	return smp
}

func TestGoldenGatesPG(t *testing.T) {
	g := loadGatesGolden(t)
	require.Equal(t, signals, g.Signals)
	require.Equal(t, defaultRules, g.Params.Rules.rules())
	assistParams := g.Params.Assist.rules()
	require.Equal(t, defaultRules.Confirm, assistParams.Confirm)
	require.NotEqual(t, defaultRules, assistParams)

	n := len(signals)
	normals, feats := detect.NewNormals(n), detect.NewFeatures(n)
	shipped, assist := newRules(defaultRules), newRules(assistParams)
	hards := make(map[string]int)
	plans, ratioOnly, assistDiffers := 0, 0, 0
	for k, row := range g.Rows {
		x := feats.Row(row.T, normals.Ratios(row.T, row.Values), false, goldenSinceChangeS)
		require.Len(t, x, len(row.X), "row %d", k)
		for i, want := range row.X {
			require.InDelta(t, want, x[i], 1e-9, "row %d column %d", k, i)
		}
		smp := gatesSample(row)
		require.Equal(t, row.Values, values(smp), "row %d: the sample gives back the row's values", k)
		fire, hard := shipped.decide(x, row.Values, smp)
		require.Equal(t, row.GatedRules, fire, "row %d", k)
		require.Equal(t, row.Hard, hard, "row %d", k)
		assistFire, assistHard := assist.decide(x, row.Values, smp)
		require.Equal(t, row.Assist, assistFire, "row %d", k)
		require.Equal(t, row.Hard, assistHard, "row %d", k)
		hards[hard]++
		if shipped.plan >= planHoldS {
			plans++
		}
		if fire && hard == "" && shipped.plan < planHoldS {
			ratioOnly++
		}
		if fire != assistFire {
			assistDiffers++
		}
	}
	assert.Positive(t, hards[HardConnections])
	assert.Positive(t, hards[HardLongTransaction])
	assert.Positive(t, hards[HardDisk])
	assert.Zero(t, hards[HardReplication])
	assert.Positive(t, plans)
	assert.Positive(t, ratioOnly)
	assert.Positive(t, assistDiffers)
}
