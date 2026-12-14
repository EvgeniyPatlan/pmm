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
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// Gates added after the 2026-12-11 lab demo, outside the golden-checked ratio decision (RatioRules.Fire). Untuned.
const (
	// p99CarryS is how long the last p99 stands in for the seconds between the sampler's 5 s reports,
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

// P99CarryS is p99CarryS for the exported latency, which is carried the same way.
const P99CarryS = p99CarryS

// Carry fills the seconds between p99 reports with the last report, for at most p99CarryS.
type Carry struct {
	p99 *float64
	at  float64
}

// Values reads the signals like Values, with p99 carried.
func (c *Carry) Values(s sample.Sample) [len(Signals)]*float64 {
	v := Values(s)
	i := signalIndex("p99_ms")
	switch {
	case v[i] != nil:
		c.p99, c.at = v[i], s.Time
	case readings(s).Status != nil && c.p99 != nil && s.Time-c.at <= p99CarryS:
		v[i] = new(*c.p99)
	}
	return v
}

// Floor caps each ratio at the value over its floor: (value + 1) / (max(normal, floor) + 1).
func Floor(ratios [len(Signals)]float64, values [len(Signals)]*float64) [len(Signals)]float64 {
	out := ratios
	for name, f := range floors {
		i := signalIndex(name)
		if values[i] != nil {
			out[i] = min(out[i], (*values[i]+eps)/(f+eps))
		}
	}
	return out
}

// rowsPerQuestion is rows read per question in this second; false when either rate is missing.
func rowsPerQuestion(values [len(Signals)]*float64) (float64, bool) {
	rows, questions := values[signalIndex("Innodb_rows_read")], values[signalIndex("Questions")]
	if rows == nil || questions == nil {
		return 0, false
	}
	return *rows / max(*questions, 1), true
}

// planSign reports many more rows read per question than normal, at a real level, with more threads running.
func planSign(floored [len(Signals)]float64, values [len(Signals)]*float64) bool {
	perQ, ok := rowsPerQuestion(values)
	ratio := floored[signalIndex("Innodb_rows_read")] / floored[signalIndex("Questions")]
	return ok && perQ >= planMinRowsPerQuestion && ratio >= planRowsPerQuestionX &&
		floored[signalIndex("Threads_running")] >= planRunningX
}
