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

package detect

import (
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

func status(running, connected float64) map[string]float64 {
	return map[string]float64{"Threads_running": running, "Threads_connected": connected, "Innodb_row_lock_current_waits": 0}
}

// none is a second whose values were not read; no floor applies.
var none [len(Signals)]*float64

func calm() []float64 {
	x := make([]float64, len(Signals)+4)
	for i := range len(Signals) {
		x[i] = 1
	}
	return x
}

func TestHardLimitDuringWarmup(t *testing.T) {
	r := NewRules(Round3Rules)
	for i := range 9 {
		fire, _ := r.Decide(calm(), none, sample.Sample{Time: float64(i), DB: &sampler.Status{Status: status(2, 100)}, MaxConnections: 151})
		assert.False(t, fire)
	}
	fire, hard := r.Decide(calm(), none, sample.Sample{Time: 10, DB: &sampler.Status{Status: status(2, 129)}, MaxConnections: 151})
	assert.True(t, fire)
	assert.Equal(t, HardConnections, hard)

	r = NewRules(Round3Rules)
	busy := 0.95
	x := calm()
	x[signalIndex("p99_ms")] = 5
	for i := range 12 {
		fire, hard = r.Decide(x, none, diskSecond(float64(i), float64(2+i), busy))
	}
	assert.True(t, fire)
	assert.Equal(t, HardDisk, hard)

	r = NewRules(Round3Rules)
	for i := range 12 {
		fire, hard = r.Decide(x, none, diskSecond(float64(i), 2, busy))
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
	r := NewRules(Round3Rules)
	for i := range Round3Rules.Confirm - 1 {
		_, hard := r.Decide(x, none, diskSecond(float64(i), float64(2+i), 0.95))
		assert.Empty(t, hard, "second %d", i)
	}
	_, hard := r.Decide(x, none, diskSecond(float64(Round3Rules.Confirm-1), float64(1+Round3Rules.Confirm), 0.95))
	assert.Equal(t, HardDisk, hard, "after %d s", Round3Rules.Confirm)

	r = NewRules(Round3Rules)
	for i := range 30 {
		busy := 0.95
		if i%8 == 7 {
			busy = 0.85
		}
		_, hard = r.Decide(x, none, diskSecond(float64(i), float64(2+i), busy))
		assert.Empty(t, hard, "busy dips below 90%% every 8 s; second %d", i)
	}
}

func TestHardDiskNeedsADatabaseSign(t *testing.T) {
	// The 2026-12-11 demo: the laptop's own disk activity, every ratio about 1.
	r := NewRules(Round3Rules)
	for i := range 60 {
		_, hard := r.Decide(calm(), none, diskSecond(float64(i), float64(2+i), 0.95))
		assert.Empty(t, hard, "second %d", i)
	}
	for _, sig := range []string{"Threads_running", "p99_ms", "Innodb_row_lock_current_waits"} {
		x := calm()
		x[signalIndex(sig)] = 3
		r = NewRules(Round3Rules)
		var hard string
		for i := range 12 {
			_, hard = r.Decide(x, none, diskSecond(float64(i), float64(2+i), 0.95))
		}
		assert.Equal(t, HardDisk, hard, sig)
	}
}

func TestRulesNeedTwoSignsOrConfirm(t *testing.T) {
	r := NewRules(Round3Rules)
	x := calm()
	x[0] = 5
	for range 9 {
		fire, _ := r.Decide(x, none, sample.Sample{})
		assert.False(t, fire)
	}
	fire, hard := r.Decide(x, none, sample.Sample{})
	assert.True(t, fire, "one sign for 10 s")
	assert.Empty(t, hard)

	r = NewRules(Round3Rules)
	x[2] = 3
	fire, _ = r.Decide(x, none, sample.Sample{})
	assert.False(t, fire)
	fire, _ = r.Decide(x, none, sample.Sample{})
	assert.True(t, fire, "two signs for 2 s")
}

func TestCaptureEnds(t *testing.T) {
	t0 := time.Unix(1_800_000_000, 0)
	tr := NewTracker("db1")
	var start, end *Event
	for i := 0; i < 200; i++ {
		ev := tr.Update(t0.Add(time.Duration(i)*time.Second), i < 5)
		if ev != nil && ev.Kind == EventStart {
			start = ev
		}
		if ev != nil && ev.Kind == EventEnd {
			end = ev
			break
		}
	}
	require.NotNil(t, start)
	require.NotNil(t, end)
	assert.Equal(t, t0, start.At)
	assert.Equal(t, t0.Add(65*time.Second), end.At)
	assert.Equal(t, start.ID, end.ID)

	var ids []string
	var first *Event
	tr = NewTracker("db1")
	for i := 0; i <= 3700; i++ {
		ev := tr.Update(t0.Add(time.Duration(i)*time.Second), true)
		if ev == nil {
			continue
		}
		if ev.Kind == EventStart {
			ids = append(ids, ev.ID)
		} else {
			if first == nil {
				first = ev
			}
			assert.Equal(t, ids[len(ids)-1], ev.ID)
		}
	}
	require.NotNil(t, first)
	assert.Equal(t, t0.Add(30*time.Minute), first.At)
	require.GreaterOrEqual(t, len(ids), 2)
	assert.NotEqual(t, ids[0], ids[1])
	assert.NotEqual(t, NewTracker("db1").Update(t0, true).ID, NewTracker("db2").Update(t0, true).ID)
}

func TestThresholds(t *testing.T) {
	th := Thresholds(ruleSigns, RuleParams{Scale: 1.5, Hold: 3, Confirm: 10}, len(Signals))
	assert.InDelta(t, 6.0, th[0], 1e-12)
	assert.InDelta(t, 3.0, th[2], 1e-12)
	assert.Zero(t, th[5])
}
