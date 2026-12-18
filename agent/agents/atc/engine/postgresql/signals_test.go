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

package postgresql

import (
	"testing"

	"github.com/stretchr/testify/assert"

	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

func ones(n int) []float64 {
	out := make([]float64, n)
	for i := range out {
		out[i] = 1
	}
	return out
}

// pg is a second of PostgreSQL readings with the given activity, on a server of 100 connections with 3 reserved.
func pg(t float64, a sampler.Activity) sample.Sample {
	return sample.Sample{Time: t, DB: &sampler.Readings{
		Activity: &a,
		Rates:    map[string]*float64{},
		Settings: &sampler.Settings{MaxConnections: 100, Reserved: 3},
	}}
}

func TestValuesOrderAndNil(t *testing.T) {
	got := values(sample.Sample{})
	assert.Len(t, got, 11)
	for _, v := range got {
		assert.Nil(t, v)
	}

	s := sample.Sample{DB: &sampler.Readings{
		Activity: &sampler.Activity{Active: 3, Total: 9, LockWaiters: 4, IdleInXact: 1, OldestXactAgeS: new(12.0), ClientBackends: 11},
		Rates: map[string]*float64{
			"xact": new(50.0), "blks_read": new(7.0), "tup_returned": new(900.0), "temp_files": new(2.0), "deadlocks_conflicts": nil,
		},
		MeanMs: new(3.5),
	}}
	got = values(s)
	assert.Len(t, got, 11)
	want := map[int]float64{0: 3, 1: 9, 2: 4, 3: 1, 4: 12, 5: 50, 6: 7, 7: 900, 8: 2, 10: 3.5}
	for i, w := range want {
		if assert.NotNil(t, got[i], signals[i]) {
			assert.InDelta(t, w, *got[i], 1e-12, signals[i])
		}
	}
	assert.Nil(t, got[9])
	assert.Equal(t, "lock_waiters", signals[2])
	assert.Equal(t, "temp_files_per_s", signals[8])
}

func TestValuesWithoutActivity(t *testing.T) {
	got := values(sample.Sample{DB: &sampler.Readings{Rates: map[string]*float64{"xact": new(5.0)}}})
	for i := range 5 {
		assert.Nil(t, got[i], signals[i])
	}
	assert.InDelta(t, 5.0, *got[signalIndex("xact_per_s")], 1e-12)
}

func TestCarryMeanMs(t *testing.T) {
	var c carry
	i := signalIndex("query_mean_ms")
	s := pg(0, sampler.Activity{})
	sampler.Of(s).MeanMs = new(4.0)
	assert.InDelta(t, 4.0, *c.values(s)[i], 1e-12)
	assert.InDelta(t, 4.0, *c.values(pg(15, sampler.Activity{}))[i], 1e-12, "carried for 15 s")
	assert.Nil(t, c.values(pg(16, sampler.Activity{}))[i], "not after 15 s")
	assert.Nil(t, c.values(sample.Sample{Time: 1})[i], "not into a second without readings")
}
