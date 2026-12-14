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
	"slices"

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

// diskSigns are the database signs, one of which must be above normal (floored ratio over shareAbove)
// for the disk hard limit to fire.
var diskSigns = []string{"Threads_running", "p99_ms", "Innodb_row_lock_current_waits"}

// Sign is a ratio limit on the signal at Index.
type Sign struct {
	Index int
	Limit float64
}

var ruleSigns = []Sign{
	{signalIndex("Threads_running"), 4}, {signalIndex("Innodb_row_lock_current_waits"), 2}, {signalIndex("p99_ms"), 4},
	{signalIndex("Threads_connected"), 2}, {signalIndex("Aborted_connects"), 4},
}

// RuleParams scale the sign limits; two signs held Hold seconds, or one held Confirm seconds, fire.
type RuleParams struct {
	Scale         float64
	Hold, Confirm int
}

// Round3Rules are the round-3 tuned values.
var Round3Rules = RuleParams{Scale: 1.0, Hold: 2, Confirm: 10}

// RatioRules applies ratio signs to one input row per second.
type RatioRules struct {
	signs []Sign
	p     RuleParams
	runs  []int
}

// NewRatioRules returns ratio rules with no history.
func NewRatioRules(signs []Sign, p RuleParams) *RatioRules {
	return &RatioRules{signs: signs, p: p, runs: make([]int, len(signs))}
}

// Fire applies the ratio signs to one input row; it must be called once per second.
func (r *RatioRules) Fire(x []float64) bool {
	held, confirmed := 0, false
	for i, s := range r.signs {
		if x[s.Index] > s.Limit*r.p.Scale {
			r.runs[i]++
		} else {
			r.runs[i] = 0
		}
		if r.runs[i] >= r.p.Hold {
			held++
		}
		confirmed = confirmed || r.runs[i] >= r.p.Confirm
	}
	return held >= 2 || confirmed
}

// Rules is the MySQL rules trigger for one service.
type Rules struct {
	p       RuleParams
	ratio   *RatioRules
	plan    int
	running []point
	disk    *point
	diskRun int
}

// NewRules returns rules with no history.
func NewRules(p RuleParams) *Rules {
	return &Rules{p: p, ratio: NewRatioRules(ruleSigns, p)}
}

// Decide applies the ratio signs, gated by the floors, the plan sign and the hard limits to one second;
// v are that second's values (p99 carried). hard names the hard limit that fired, if any.
func (r *Rules) Decide(x []float64, v [len(Signals)]*float64, s sample.Sample) (bool, string) {
	var ratios [len(Signals)]float64
	copy(ratios[:], x[:len(Signals)])
	floored := Floor(ratios, v)
	gated := slices.Clone(x)
	for i := range Signals {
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

func (r *Rules) hard(s sample.Sample, floored [len(Signals)]float64) string {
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

func dbAboveNormal(floored [len(Signals)]float64) bool {
	for _, name := range diskSigns {
		if floored[signalIndex(name)] > shareAbove {
			return true
		}
	}
	return false
}

func signalIndex(name string) int {
	for i, s := range Signals {
		if s == name {
			return i
		}
	}
	panic("unknown signal " + name)
}

// Thresholds are the ratio limits per signal; 0 for a signal with no rule.
func Thresholds(signs []Sign, p RuleParams, n int) []float64 {
	out := make([]float64, n)
	for _, s := range signs {
		out[s.Index] = s.Limit * p.Scale
	}
	return out
}

// Round3Thresholds are the round-3 ratio limits per MySQL signal.
func Round3Thresholds() [len(Signals)]float64 {
	return [len(Signals)]float64(Thresholds(ruleSigns, Round3Rules, len(Signals)))
}
