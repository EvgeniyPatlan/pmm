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
	"slices"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// Hard limits that fire alone, also during warm-up. The disk, long transaction and replication limits must hold
// for the rules' confirm time; the disk limit also needs a database sign above normal (diskSigns).
const (
	HardDisk            = "disk"
	HardConnections     = "connections"
	HardLongTransaction = "long_transaction"
	HardReplication     = "replication"
)

// Gates outside the ratio decision (RatioRules.Fire). Untuned.
const (
	connectionsShare = 0.8
	diskBusy         = 0.9
	risingS          = 5.0
	diskFreshS       = 10.0
	// A long transaction: a session idle in transaction with the oldest transaction at least longXactS old.
	longXactS = 300.0
	// Floors on the normal a ratio sign is measured against: a ratio from a near-idle normal says nothing.
	activeFloor      = 2.0
	connectionsFloor = 20.0
	meanFloorMs      = 1.0
	// Untuned; 14 or more lock waiters on a quiet normal fire.
	lockWaitersFloor = 6.0
	// The plan sign: tuples returned per transaction at least planTuplesPerXactX times its normal and at least
	// planMinTuplesPerXact, with active sessions at least planActiveX times their floored normal, for planHoldS.
	planTuplesPerXactX   = 4.0
	planMinTuplesPerXact = 1000.0
	planActiveX          = 2.0
	planHoldS            = 10
)

var floors = map[string]float64{
	"active":        activeFloor,
	"connections":   connectionsFloor,
	"query_mean_ms": meanFloorMs,
	"lock_waiters":  lockWaitersFloor,
}

// diskSigns are the database signs, one of which must be above normal (floored ratio over shareAbove)
// for the disk hard limit to fire.
var diskSigns = []string{"active", "query_mean_ms", "lock_waiters"}

var ruleSigns = []detect.Sign{
	{Index: signalIndex("active"), Limit: signLimitHigh},
	{Index: signalIndex("lock_waiters"), Limit: signLimitLow},
	{Index: signalIndex("query_mean_ms"), Limit: signLimitHigh},
	{Index: signalIndex("connections"), Limit: signLimitLow},
	{Index: signalIndex("temp_files_per_s"), Limit: signLimitHigh},
}

// Sign limits, and the rounds a rule holds before it fires.
const (
	signLimitHigh = 4
	signLimitLow  = 2
	roundHold     = 2
	roundConfirm  = 10
)

// defaultRules are the untuned rule values.
var defaultRules = detect.RuleParams{Scale: 1.0, Hold: roundHold, Confirm: roundConfirm}

// rules is the PostgreSQL rules trigger for one service.
type rules struct {
	p       detect.RuleParams
	ratio   *detect.RatioRules
	plan    int
	active  []point
	disk    *point
	diskRun int
	longRun int
	replRun int
}

func newRules(p detect.RuleParams) *rules {
	return &rules{p: p, ratio: detect.NewRatioRules(ruleSigns, p)}
}

// decide applies the ratio signs, gated by the floors, the plan sign and the hard limits to one second;
// v are that second's values (query_mean_ms carried). The string names the hard limit that fired, if any.
func (r *rules) decide(x []float64, v []*float64, s sample.Sample) (bool, string) {
	floored := floor(x[:len(signals)], v)
	gated := slices.Clone(x)
	for i := range signals {
		gated[i] = min(x[i], floored[i])
	}
	fire := r.ratio.Fire(gated)
	r.plan++
	if !planSign(floored, v) {
		r.plan = 0
	}
	hard := r.hard(s, floored)
	return fire || r.plan >= planHoldS || hard != "", hard
}

func (r *rules) hard(s sample.Sample, floored []float64) string {
	db := readings(s)
	r.replRun++
	if !replicationBehind(db) {
		r.replRun = 0
	}
	a := db.Activity
	if a == nil {
		r.longRun = 0
		return r.replicationHard()
	}
	r.longRun++
	if !longTransaction(a) {
		r.longRun = 0
	}
	disk := r.diskHard(s, float64(a.Active), floored)
	switch {
	case connectionsFull(db):
		return HardConnections
	case r.longRun >= r.p.Confirm:
		return HardLongTransaction
	case r.replicationHard() != "":
		return HardReplication
	case disk:
		return HardDisk
	}
	return ""
}

// replicationHard names the replication limit once replication has been behind for the confirm time.
func (r *rules) replicationHard() string {
	if r.replRun >= r.p.Confirm {
		return HardReplication
	}
	return ""
}

// diskHard tracks disk busy and active sessions, and reports disk busy for the confirm time with active sessions
// rising and a database sign above normal.
func (r *rules) diskHard(s sample.Sample, active float64, floored []float64) bool {
	k := 0
	for k < len(r.active) && r.active[k].t < s.Time-risingS {
		k++
	}
	r.active = append(r.active[k:], point{s.Time, active})
	if s.Host != nil && s.Host.DiskBusy != nil {
		r.disk = &point{s.Time, *s.Host.DiskBusy}
	}
	rising := active > r.active[0].v
	if r.disk != nil && s.Time-r.disk.t <= diskFreshS && r.disk.v > diskBusy {
		r.diskRun++
	} else {
		r.diskRun = 0
	}
	return r.diskRun >= r.p.Confirm && rising && dbAboveNormal(floored)
}

// connectionsFull reports client backends at the connections share of the usable connections; false while the settings are unknown.
func connectionsFull(db *sampler.Readings) bool {
	if db.Activity == nil || db.Settings == nil {
		return false
	}
	usable := db.Settings.MaxConnections - db.Settings.Reserved
	return usable > 0 && float64(db.Activity.ClientBackends) >= connectionsShare*float64(usable)
}

// longTransaction reports a session idle in transaction with the oldest transaction at least longXactS old.
func longTransaction(a *sampler.Activity) bool {
	return a != nil && a.IdleInXact >= 1 && a.OldestXactAgeS != nil && *a.OldestXactAgeS >= longXactS
}

// replicationBehind reports a standby whose expected WAL receiver is not streaming or whose replay lag, less the
// configured apply delay, is over replicaLagS.
func replicationBehind(db *sampler.Readings) bool {
	rep := db.Replication
	if rep == nil || !rep.InRecovery {
		return false
	}
	return (rep.ReceiverExpected && !rep.Streaming) || (rep.LagS != nil && *rep.LagS-rep.ApplyDelayS > replicaLagS)
}

func dbAboveNormal(floored []float64) bool {
	for _, name := range diskSigns {
		if floored[signalIndex(name)] > shareAbove {
			return true
		}
	}
	return false
}

// floor caps each ratio at the value over its floor: (value + 1) / (max(normal, floor) + 1).
func floor(ratios []float64, vals []*float64) []float64 {
	out := slices.Clone(ratios)
	for name, f := range floors {
		i := signalIndex(name)
		if vals[i] != nil {
			out[i] = min(out[i], (*vals[i]+eps)/(f+eps))
		}
	}
	return out
}

// tuplesPerXact is tuples returned per transaction in this second; false when either rate is missing.
func tuplesPerXact(vals []*float64) (float64, bool) {
	tuples, xact := vals[signalIndex("tup_returned_per_s")], vals[signalIndex("xact_per_s")]
	if tuples == nil || xact == nil {
		return 0, false
	}
	return *tuples / max(*xact, 1), true
}

// planShift reports many more tuples returned per transaction than normal, at a real level.
func planShift(floored []float64, vals []*float64) bool {
	perXact, ok := tuplesPerXact(vals)
	ratio := floored[signalIndex("tup_returned_per_s")] / floored[signalIndex("xact_per_s")]
	return ok && perXact >= planMinTuplesPerXact && ratio >= planTuplesPerXactX
}

// planSign reports a plan shift with more sessions active.
func planSign(floored []float64, vals []*float64) bool {
	return planShift(floored, vals) && floored[signalIndex("active")] >= planActiveX
}
