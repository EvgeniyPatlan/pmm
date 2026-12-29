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
	"slices"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// Hard limits that fire alone, also during warm-up. The disk limit must hold for the rules' confirm time
// with a database sign above normal (diskSigns): disk busy alone is often the host's own I/O.
const (
	HardDisk        = "disk"
	HardConnections = "connections"
)

const (
	connectionsShare = 0.8
	diskBusy         = 0.9
	risingS          = 5.0
	diskFreshS       = 10.0
)

// Gates outside the golden-checked ratio decision (RatioRules.Fire). Untuned.
const (
	// How long the last p99 stands in for the seconds between the sampler's 5 s reports,
	// as the lab recorder did; the histogram window is 15 s.
	p99CarryS = 15.0
	// Floors on the normal a ratio sign is measured against: a ratio from a near-idle normal says nothing.
	// They sit at or below the lab's warm normals (running 2, connected 17, p99 7-20 ms).
	runningFloor   = 2.0
	connectedFloor = 20.0
	p99FloorMs     = 10.0
	// The plan sign: rows read per question at least planRowsPerQuestionX times its normal and at least
	// planMinRowsPerQuestion, with Threads_running at least planRunningX times its floored normal, for planHoldS.
	planRowsPerQuestionX   = 4.0
	planMinRowsPerQuestion = 100.0
	planRunningX           = 2.0
	planHoldS              = 10
)

var floors = map[string]float64{"Threads_running": runningFloor, "Threads_connected": connectedFloor, "p99_ms": p99FloorMs}

// diskSigns are the database signs, one of which must be above normal (floored ratio over shareAbove)
// for the disk hard limit to fire.
var diskSigns = []string{"Threads_running", "p99_ms", "Innodb_row_lock_current_waits"}

// Sign limits, and the rounds a rule holds before it fires.
const (
	signLimitHigh = 4
	signLimitLow  = 2
	roundHold     = 2
	roundConfirm  = 10
)

var ruleSigns = []detect.Sign{
	{Index: signalIndex("Threads_running"), Limit: signLimitHigh},
	{Index: signalIndex("Innodb_row_lock_current_waits"), Limit: signLimitLow},
	{Index: signalIndex("p99_ms"), Limit: signLimitHigh},
	{Index: signalIndex("Threads_connected"), Limit: signLimitLow},
	{Index: signalIndex("Aborted_connects"), Limit: signLimitHigh},
}

// round3Rules are the round-3 tuned values.
var round3Rules = detect.RuleParams{Scale: 1.0, Hold: roundHold, Confirm: roundConfirm}

// rules is the MySQL rules trigger for one service.
type rules struct {
	p       detect.RuleParams
	ratio   *detect.RatioRules
	plan    int
	running []point
	disk    *point
	diskRun int
}

func newRules(p detect.RuleParams) *rules {
	return &rules{p: p, ratio: detect.NewRatioRules(ruleSigns, p)}
}

// decide applies the ratio signs, gated by the floors, the plan sign and the hard limits to one second;
// v are that second's values (p99 carried). The string names the hard limit that fired, if any.
func (r *rules) decide(x []float64, v []*float64, s sample.Sample) (bool, string) {
	floored := floor(x[:len(signals)], v)
	gated := slices.Clone(x)
	for i := range signals {
		gated[i] = min(x[i], f32(floored[i]))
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
	st := readings(s)
	if st.Status == nil {
		return ""
	}
	connected, running := st.Status["Threads_connected"], st.Status["Threads_running"]
	if s.MaxConnections > 0 && connected > connectionsShare*float64(s.MaxConnections) {
		return HardConnections
	}
	k := 0
	for k < len(r.running) && r.running[k].t < s.Time-risingS {
		k++
	}
	r.running = append(r.running[k:], point{s.Time, running})
	if s.Host != nil && s.Host.DiskBusy != nil {
		r.disk = &point{s.Time, *s.Host.DiskBusy}
	}
	rising := running > r.running[0].v
	if r.disk != nil && s.Time-r.disk.t <= diskFreshS && r.disk.v > diskBusy {
		r.diskRun++
	} else {
		r.diskRun = 0
	}
	if r.diskRun >= r.p.Confirm && rising && dbAboveNormal(floored) {
		return HardDisk
	}
	return ""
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

// rowsPerQuestion is rows read per question in this second; false when either rate is missing.
func rowsPerQuestion(vals []*float64) (float64, bool) {
	rows, questions := vals[signalIndex("Innodb_rows_read")], vals[signalIndex("Questions")]
	if rows == nil || questions == nil {
		return 0, false
	}
	return *rows / max(*questions, 1), true
}

// planSign reports many more rows read per question than normal, at a real level, with more threads running.
func planSign(floored []float64, vals []*float64) bool {
	perQ, ok := rowsPerQuestion(vals)
	ratio := floored[signalIndex("Innodb_rows_read")] / floored[signalIndex("Questions")]
	return ok && perQ >= planMinRowsPerQuestion && ratio >= planRowsPerQuestionX &&
		floored[signalIndex("Threads_running")] >= planRunningX
}
