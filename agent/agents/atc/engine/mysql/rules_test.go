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

package mysql

import (
	"testing"

	"github.com/stretchr/testify/assert"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

func status(running, connected float64) map[string]float64 {
	return map[string]float64{"Threads_running": running, "Threads_connected": connected, "Innodb_row_lock_current_waits": 0}
}

// none is a second whose values were not read; no floor applies.
var none = make([]*float64, len(signals))

func calm() []float64 {
	x := make([]float64, len(signals)+4)
	for i := range len(signals) {
		x[i] = 1
	}
	return x
}

func TestHardLimitDuringWarmup(t *testing.T) {
	r := newRules(round3Rules)
	for i := range 9 {
		fire, _ := r.decide(calm(), none, sample.Sample{Time: float64(i), DB: &sampler.Status{Status: status(2, 100)}, MaxConnections: 151})
		assert.False(t, fire)
	}
	fire, hard := r.decide(calm(), none, sample.Sample{Time: 10, DB: &sampler.Status{Status: status(2, 129)}, MaxConnections: 151})
	assert.True(t, fire)
	assert.Equal(t, HardConnections, hard)

	r = newRules(round3Rules)
	busy := 0.95
	x := calm()
	x[signalIndex("p99_ms")] = 5
	for i := range 12 {
		fire, hard = r.decide(x, none, diskSecond(float64(i), float64(2+i), busy))
	}
	assert.True(t, fire)
	assert.Equal(t, HardDisk, hard)

	r = newRules(round3Rules)
	for i := range 12 {
		fire, hard = r.decide(x, none, diskSecond(float64(i), 2, busy))
	}
	assert.Empty(t, hard, "running threads are not rising")
}

// diskSecond is one second with the given running threads and disk busy.
func diskSecond(t, running, busy float64) sample.Sample {
	return sample.Sample{Time: t, DB: &sampler.Status{Status: status(running, 10)}, MaxConnections: 151, Host: &sample.Host{DiskBusy: &busy}}
}

func TestHardDiskHoldsForTheConfirmTime(t *testing.T) {
	x := calm()
	x[signalIndex("p99_ms")] = 5
	r := newRules(round3Rules)
	for i := range round3Rules.Confirm - 1 {
		_, hard := r.decide(x, none, diskSecond(float64(i), float64(2+i), 0.95))
		assert.Empty(t, hard, "second %d", i)
	}
	_, hard := r.decide(x, none, diskSecond(float64(round3Rules.Confirm-1), float64(1+round3Rules.Confirm), 0.95))
	assert.Equal(t, HardDisk, hard, "after %d s", round3Rules.Confirm)

	r = newRules(round3Rules)
	for i := range 30 {
		busy := 0.95
		if i%8 == 7 {
			busy = 0.85
		}
		_, hard = r.decide(x, none, diskSecond(float64(i), float64(2+i), busy))
		assert.Empty(t, hard, "busy dips below 90%% every 8 s; second %d", i)
	}
}

func TestHardDiskNeedsADatabaseSign(t *testing.T) {
	// The 2026-12-11 demo: the laptop's own disk activity, every ratio about 1.
	r := newRules(round3Rules)
	for i := range 60 {
		_, hard := r.decide(calm(), none, diskSecond(float64(i), float64(2+i), 0.95))
		assert.Empty(t, hard, "second %d", i)
	}
	for _, sig := range []string{"Threads_running", "p99_ms", "Innodb_row_lock_current_waits"} {
		x := calm()
		x[signalIndex(sig)] = 3
		r = newRules(round3Rules)
		var hard string
		for i := range 12 {
			_, hard = r.decide(x, none, diskSecond(float64(i), float64(2+i), 0.95))
		}
		assert.Equal(t, HardDisk, hard, sig)
	}
}

func TestRulesNeedTwoSignsOrConfirm(t *testing.T) {
	r := newRules(round3Rules)
	x := calm()
	x[0] = 5
	for range 9 {
		fire, _ := r.decide(x, none, sample.Sample{})
		assert.False(t, fire)
	}
	fire, hard := r.decide(x, none, sample.Sample{})
	assert.True(t, fire, "one sign for 10 s")
	assert.Empty(t, hard)

	r = newRules(round3Rules)
	x[2] = 3
	fire, _ = r.decide(x, none, sample.Sample{})
	assert.False(t, fire)
	fire, _ = r.decide(x, none, sample.Sample{})
	assert.True(t, fire, "two signs for 2 s")
}

func TestThresholds(t *testing.T) {
	th := detect.Thresholds(ruleSigns, detect.RuleParams{Scale: 1.5, Hold: 3, Confirm: 10}, len(signals))
	assert.InDelta(t, 6.0, th[0], 1e-12)
	assert.InDelta(t, 3.0, th[2], 1e-12)
	assert.Zero(t, th[5])
}
