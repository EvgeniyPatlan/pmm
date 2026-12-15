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

// Package detect is the engine-neutral part of turning samples into captures (spec 7.5): normals, features, ratio
// rules, the shadow classifier, the disk write latency, capture tracking and retyping. Normals, features, ratio
// rules and classifier are ports of pmm-capture-lab nvr/features.py and nvr/policies.py.
package detect

import (
	"slices"
)

const (
	normalWindowS    = 600.0
	warmupS          = 600.0
	recomputeS       = 10.0
	eps              = 1.0
	shareAbove       = 2.0
	captureStateCapS = 600.0
)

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
