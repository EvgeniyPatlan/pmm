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
	"testing"

	"github.com/stretchr/testify/assert"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// none is a second whose values were not read; no floor applies.
var none = make([]*float64, len(signals))

func calm() []float64 {
	return ones(len(signals) + 4)
}

func TestThresholdsLength(t *testing.T) {
	th := detect.Thresholds(ruleSigns, defaultRules, len(signals))
	assert.Len(t, th, 11)
	assert.InDelta(t, 4.0, th[signalIndex("active")], 1e-12)
	assert.InDelta(t, 2.0, th[signalIndex("lock_waiters")], 1e-12)
	assert.InDelta(t, 4.0, th[signalIndex("query_mean_ms")], 1e-12)
	assert.InDelta(t, 2.0, th[signalIndex("connections")], 1e-12)
	assert.InDelta(t, 4.0, th[signalIndex("temp_files_per_s")], 1e-12)
	assert.Zero(t, th[signalIndex("xact_per_s")])
}

func TestRulesFireOnTwoSignsHeld(t *testing.T) {
	r := newRules(defaultRules)
	x := calm()
	x[signalIndex("active")] = 5
	x[signalIndex("lock_waiters")] = 3
	fire, _ := r.decide(x, none, sample.Sample{})
	assert.False(t, fire)
	fire, hard := r.decide(x, none, sample.Sample{})
	assert.True(t, fire, "two signs for 2 s")
	assert.Empty(t, hard)

	r = newRules(defaultRules)
	x = calm()
	x[signalIndex("active")] = 5
	for range defaultRules.Confirm - 1 {
		fire, _ = r.decide(x, none, sample.Sample{})
		assert.False(t, fire)
	}
	fire, _ = r.decide(x, none, sample.Sample{})
	assert.True(t, fire, "one sign for 10 s")
}

func TestFloorsSuppressIdleNormal(t *testing.T) {
	x := calm()
	x[signalIndex("active")] = 18
	x[signalIndex("lock_waiters")] = 3
	v := make([]*float64, len(signals))
	v[signalIndex("active")] = new(1.0)
	r := newRules(defaultRules)
	for i := range 5 {
		fire, _ := r.decide(x, v, sample.Sample{})
		assert.False(t, fire, "1 active from a normal of 0.1; second %d", i)
	}

	r = newRules(defaultRules)
	var fire bool
	for range 2 {
		fire, _ = r.decide(x, none, sample.Sample{})
	}
	assert.True(t, fire, "without a value no floor applies")
}

func TestHardLimitConnections(t *testing.T) {
	r := newRules(defaultRules)
	fire, hard := r.decide(calm(), none, pg(0, sampler.Activity{Total: 10, ClientBackends: 77}))
	assert.False(t, fire)
	assert.Empty(t, hard)
	fire, hard = r.decide(calm(), none, pg(1, sampler.Activity{Total: 10, ClientBackends: 78}))
	assert.True(t, fire, "78 of usable 97, during warm-up")
	assert.Equal(t, HardConnections, hard)

	s := pg(2, sampler.Activity{ClientBackends: 99})
	sampler.Of(s).Settings = nil
	_, hard = r.decide(calm(), none, s)
	assert.Empty(t, hard, "settings unknown")
}

func TestHardLimitLongTransaction(t *testing.T) {
	long := sampler.Activity{IdleInXact: 1, OldestXactAgeS: new(301.0)}
	r := newRules(defaultRules)
	var fire bool
	var hard string
	for i := range defaultRules.Confirm - 1 {
		fire, hard = r.decide(calm(), none, pg(float64(i), long))
		assert.False(t, fire, "second %d", i)
		assert.Empty(t, hard, "second %d", i)
	}
	fire, hard = r.decide(calm(), none, pg(9, long))
	assert.True(t, fire, "for 10 s")
	assert.Equal(t, HardLongTransaction, hard)

	r = newRules(defaultRules)
	for i := range 30 {
		a := long
		if i%8 == 7 {
			a.IdleInXact = 0
		}
		_, hard = r.decide(calm(), none, pg(float64(i), a))
		assert.Empty(t, hard, "no idle in transaction every 8 s; second %d", i)
	}

	r = newRules(defaultRules)
	young := sampler.Activity{IdleInXact: 1, OldestXactAgeS: new(299.0)}
	for i := range 20 {
		_, hard = r.decide(calm(), none, pg(float64(i), young))
		assert.Empty(t, hard, "second %d", i)
	}
}

// diskSecond is one second with the given active sessions and disk busy.
func diskSecond(t, active, busy float64) sample.Sample {
	s := pg(t, sampler.Activity{Active: int(active), Total: 10, ClientBackends: 10})
	s.Host = &sample.Host{DiskBusy: &busy}
	return s
}

func TestHardDisk(t *testing.T) {
	x := calm()
	x[signalIndex("query_mean_ms")] = 5
	r := newRules(defaultRules)
	var hard string
	for i := range defaultRules.Confirm - 1 {
		_, hard = r.decide(x, none, diskSecond(float64(i), float64(2+i), 0.95))
		assert.Empty(t, hard, "second %d", i)
	}
	_, hard = r.decide(x, none, diskSecond(9, 11, 0.95))
	assert.Equal(t, HardDisk, hard)

	r = newRules(defaultRules)
	for i := range 30 {
		_, hard = r.decide(calm(), none, diskSecond(float64(i), float64(2+i), 0.95))
		assert.Empty(t, hard, "no database sign; second %d", i)
	}

	r = newRules(defaultRules)
	for i := range 30 {
		_, hard = r.decide(x, none, diskSecond(float64(i), 2, 0.95))
		assert.Empty(t, hard, "active sessions not rising; second %d", i)
	}
}

func TestPlanSign(t *testing.T) {
	x := calm()
	x[signalIndex("tup_returned_per_s")] = 9
	x[signalIndex("active")] = 3
	v := make([]*float64, len(signals))
	v[signalIndex("tup_returned_per_s")] = new(200000.0)
	v[signalIndex("xact_per_s")] = new(100.0)
	r := newRules(defaultRules)
	var fire bool
	for i := range planHoldS - 1 {
		fire, _ = r.decide(x, v, sample.Sample{})
		assert.False(t, fire, "second %d", i)
	}
	fire, _ = r.decide(x, v, sample.Sample{})
	assert.True(t, fire, "plan sign for 10 s")

	v[signalIndex("tup_returned_per_s")] = new(90000.0)
	r = newRules(defaultRules)
	for i := range 20 {
		fire, _ = r.decide(x, v, sample.Sample{})
		assert.False(t, fire, "900 tuples per transaction; second %d", i)
	}
}

// lockWaitersHeld runs seconds of the given lock waiters over a normal of 0 and reports whether any second fired.
func lockWaitersHeld(waiters float64, seconds int) bool {
	x := calm()
	x[signalIndex("lock_waiters")] = waiters + 1
	v := make([]*float64, len(signals))
	v[signalIndex("lock_waiters")] = new(waiters)
	r := newRules(defaultRules)
	fired := false
	for range seconds {
		fire, _ := r.decide(x, v, sample.Sample{})
		fired = fired || fire
	}
	return fired
}

func TestLockWaitersFloorIgnoresLoadWaves(t *testing.T) {
	assert.False(t, lockWaitersHeld(12, 15), "12 waiters on a normal of 0")
}

func TestLockWaitersFloorStillFiresOnStorm(t *testing.T) {
	assert.True(t, lockWaitersHeld(20, 15), "20 waiters on a normal of 0")
}

// standby is one second on a standby with the given receiver state and replay lag.
func standby(t float64, streaming bool, lag *float64) sample.Sample {
	s := pg(t, sampler.Activity{Total: 10, ClientBackends: 10})
	sampler.Of(s).Replication = &sampler.Replication{InRecovery: true, Streaming: streaming, ReceiverExpected: true, LagS: lag}
	return s
}

func standbyOf(t float64, rep sampler.Replication) sample.Sample {
	s := pg(t, sampler.Activity{Total: 10, ClientBackends: 10})
	sampler.Of(s).Replication = &rep
	return s
}

func replicationFires(t *testing.T, rep sampler.Replication) bool {
	t.Helper()
	r := newRules(defaultRules)
	var hard string
	for i := range defaultRules.Confirm {
		_, hard = r.decide(calm(), none, standbyOf(float64(i), rep))
	}
	return hard == HardReplication
}

func TestReplicationDelayedStandby(t *testing.T) {
	assert.False(t, replicationFires(t, sampler.Replication{
		InRecovery: true, Streaming: true, ReceiverExpected: true, LagS: new(340.0), ApplyDelayS: 300,
	}), "lag 340 s with a 300 s delay")
	assert.True(t, replicationFires(t, sampler.Replication{
		InRecovery: true, Streaming: true, ReceiverExpected: true, LagS: new(400.0), ApplyDelayS: 300,
	}), "lag 400 s with a 300 s delay is 100 s behind the delay")
	assert.True(t, replicationFires(t, sampler.Replication{
		InRecovery: true, Streaming: true, ReceiverExpected: true, LagS: new(400.0), ApplyDelayS: 60,
	}), "lag 400 s with a 60 s delay")
}

func TestReplicationArchiveOnlyStandby(t *testing.T) {
	assert.False(t, replicationFires(t, sampler.Replication{InRecovery: true}), "no receiver expected")
	assert.True(t, replicationFires(t, sampler.Replication{InRecovery: true, ReceiverExpected: true}), "receiver expected")
}

func TestReplicationHardLimitHoldsConfirm(t *testing.T) {
	r := newRules(defaultRules)
	for i := range defaultRules.Confirm - 1 {
		fire, hard := r.decide(calm(), none, standby(float64(i), true, new(75.0)))
		assert.False(t, fire, "second %d", i)
		assert.Empty(t, hard, "second %d", i)
	}
	fire, hard := r.decide(calm(), none, standby(9, true, new(75.0)))
	assert.True(t, fire, "10th second")
	assert.Equal(t, HardReplication, hard)

	r = newRules(defaultRules)
	for i := range 30 {
		lag := new(75.0)
		if i%8 == 7 {
			lag = new(5.0)
		}
		_, hard = r.decide(calm(), none, standby(float64(i), true, lag))
		assert.Empty(t, hard, "lag drops every 8 s; second %d", i)
	}
}

func TestReplicationReceiverDown(t *testing.T) {
	r := newRules(defaultRules)
	var hard string
	for i := range defaultRules.Confirm {
		_, hard = r.decide(calm(), none, standby(float64(i), false, nil))
	}
	assert.Equal(t, HardReplication, hard)
}

func TestReplicationCaughtUp(t *testing.T) {
	r := newRules(defaultRules)
	for i := range 30 {
		fire, hard := r.decide(calm(), none, standby(float64(i), true, new(0.0)))
		assert.False(t, fire, "second %d", i)
		assert.Empty(t, hard, "second %d", i)
	}

	r = newRules(defaultRules)
	for i := range 30 {
		fire, hard := r.decide(calm(), none, pg(float64(i), sampler.Activity{Total: 10, ClientBackends: 10}))
		assert.False(t, fire, "primary; second %d", i)
		assert.Empty(t, hard, "primary; second %d", i)
	}
}

func TestReplicationIndependentOfActivity(t *testing.T) {
	r := newRules(defaultRules)
	var hard string
	for i := range defaultRules.Confirm {
		s := standby(float64(i), true, new(75.0))
		sampler.Of(s).Activity = nil
		_, hard = r.decide(calm(), none, s)
	}
	assert.Equal(t, HardReplication, hard)
}
