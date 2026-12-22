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

	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// signals are the per-service inputs, in the order the classifier weights use.
var signals = []string{
	"Threads_running", "Threads_connected", "Innodb_row_lock_current_waits", "Innodb_row_lock_waits",
	"Innodb_row_lock_time", "Questions", "Innodb_buffer_pool_reads", "Innodb_rows_read", "Select_scan",
	"Aborted_connects", "p99_ms",
}

const (
	eps        = 1.0
	shareAbove = 2.0
)

var gauges = []string{"Threads_running", "Threads_connected", "Innodb_row_lock_current_waits"}

// values reads the signals from a sample; all are nil when the global status was not read.
func values(s sample.Sample) []*float64 {
	out := make([]*float64, len(signals))
	st := sampler.Of(s)
	if st == nil || st.Status == nil {
		return out
	}
	for i, name := range signals {
		switch {
		case name == "p99_ms":
			if st.P99 != nil {
				out[i] = new(*st.P99 * msPerS)
			}
		case slices.Contains(gauges, name):
			v, ok := st.Status[name]
			if ok {
				out[i] = new(v)
			}
		default:
			out[i] = st.Rates[name]
		}
	}
	return out
}

// readings returns the MySQL readings of s, empty when it has none.
func readings(s sample.Sample) *sampler.Status {
	st := sampler.Of(s)
	if st == nil {
		return &sampler.Status{}
	}
	return st
}

func signalIndex(name string) int {
	for i, s := range signals {
		if s == name {
			return i
		}
	}
	panic("unknown signal " + name)
}

// f32 rounds like the lab, which stored features as float32.
func f32(v float64) float64 {
	return float64(float32(v))
}

type point struct{ t, v float64 }

// carry fills the seconds between p99 reports with the last report, for at most p99CarryS.
type carry struct {
	p99 *float64
	at  float64
}

// values reads the signals like values, with p99 carried.
func (c *carry) values(s sample.Sample) []*float64 {
	v := values(s)
	i := signalIndex("p99_ms")
	switch {
	case v[i] != nil:
		c.p99, c.at = v[i], s.Time
	case readings(s).Status != nil && c.p99 != nil && s.Time-c.at <= p99CarryS:
		v[i] = new(*c.p99)
	}
	return v
}

// latCarry keeps the last latency report for p99CarryS, so the exported latency does not vanish in the
// seconds between the sampler's 5 s histogram reads.
type latCarry struct {
	p50, p99 *float64
	at       float64
}

func (c *latCarry) values(smp sample.Sample) (*float64, *float64) {
	st := readings(smp)
	switch {
	case st.P50 != nil || st.P99 != nil:
		c.p50, c.p99, c.at = st.P50, st.P99, smp.Time
	case smp.Time-c.at > p99CarryS:
		c.p50, c.p99 = nil, nil
	}
	return c.p50, c.p99
}

// msPerS is the milliseconds in a second.
const msPerS = 1000
