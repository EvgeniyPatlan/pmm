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

// Package detect turns samples into captures: normals, features, the round-3 rules, the shadow classifier and the
// incident type (spec 7.5). Normals, features, rules and classifier are ports of pmm-capture-lab nvr/features.py
// and nvr/policies.py, checked against golden vectors from that code.
package detect

import (
	"slices"

	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// Signals are the per-service inputs, in the order the classifier weights use.
var Signals = [11]string{
	"Threads_running", "Threads_connected", "Innodb_row_lock_current_waits", "Innodb_row_lock_waits",
	"Innodb_row_lock_time", "Questions", "Innodb_buffer_pool_reads", "Innodb_rows_read", "Select_scan",
	"Aborted_connects", "p99_ms",
}

const (
	normalWindowS    = 600.0
	warmupS          = 600.0
	recomputeS       = 10.0
	eps              = 1.0
	shareAbove       = 2.0
	captureStateCapS = 600.0
)

var gauges = []string{"Threads_running", "Threads_connected", "Innodb_row_lock_current_waits"}

// Values reads the signals from a sample; all are nil when the global status was not read.
func Values(s sample.Sample) [len(Signals)]*float64 {
	var out [len(Signals)]*float64
	st := sampler.Of(s)
	if st == nil || st.Status == nil {
		return out
	}
	for i, name := range Signals {
		switch {
		case name == "p99_ms":
			if st.P99 != nil {
				out[i] = new(*st.P99 * 1000)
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

type point struct{ t, v float64 }

// Normals keeps each signal's trailing 10-minute median, recomputed every 10 s.
type Normals struct {
	hist   [][]point
	normal []*float64
	at     *float64
	first  *float64
}

// NewNormals returns empty normals for n signals.
func NewNormals(n int) *Normals {
	return &Normals{hist: make([][]point, n), normal: make([]*float64, n)}
}

// Warm reports whether the normals have seen 10 minutes since the first value.
func (n *Normals) Warm(t float64) bool {
	return n.first != nil && t-*n.first >= warmupS
}

// Ratios returns (value + 1) / (normal + 1) per signal; 1 when the value or the normal is missing.
func (n *Normals) Ratios(t float64, values []*float64) []float64 {
	return n.RatiosShown(t, values, values)
}

// RatiosShown is Ratios for the shown values, while only values enter the normals:
// a value shown again in later seconds (a carried p99) counts once in its normal.
func (n *Normals) RatiosShown(t float64, values, shown []*float64) []float64 {
	if n.first == nil {
		n.first = new(t)
	}
	if n.at == nil || t-*n.at >= recomputeS {
		n.recompute(t)
	}
	for i, v := range values {
		if v == nil {
			continue
		}
		n.hist[i] = append(n.hist[i], point{t, *v})
		if n.normal[i] == nil {
			n.normal[i] = new(*v)
		}
	}
	out := make([]float64, len(shown))
	for i, v := range shown {
		out[i] = 1
		if v != nil && n.normal[i] != nil {
			out[i] = (*v + eps) / (*n.normal[i] + eps)
		}
	}
	return out
}

func (n *Normals) recompute(t float64) {
	n.at = new(t)
	for i, h := range n.hist {
		h = trailing(h, t)
		n.hist[i] = h
		if len(h) > 0 {
			n.normal[i] = new(median(h))
		}
	}
}

// trailing drops the points older than the normal window before t.
func trailing(h []point, t float64) []point {
	k := 0
	for k < len(h) && h[k].t < t-normalWindowS {
		k++
	}
	return h[k:]
}

func median(h []point) float64 {
	vs := make([]float64, len(h))
	for i, p := range h {
		vs[i] = p.v
	}
	slices.Sort(vs)
	m := len(vs) / 2
	if len(vs)%2 == 1 {
		return vs[m]
	}
	return (vs[m-1] + vs[m]) / 2
}
