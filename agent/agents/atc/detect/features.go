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

// Features adds the 60 s and 300 s share of seconds with any signal above 2x normal, and the capture state.
type Features struct {
	flags []bool
}

// NewFeatures returns features with empty history.
func NewFeatures() *Features {
	return &Features{}
}

// f32 rounds like the lab, which stored features as float32.
func f32(v float64) float64 {
	return float64(float32(v))
}

// Row builds the 15-column policy input: 11 ratios, two shares, capture open, and time since the capture state changed.
func (f *Features) Row(_ float64, ratios [len(Signals)]float64, captureOpen bool, sinceChangeS float64) [15]float64 {
	var x [15]float64
	flag := false
	for i, r := range ratios {
		x[i] = f32(r)
		flag = flag || r > shareAbove
	}
	f.flags = append(f.flags, flag)
	if len(f.flags) > 300 {
		f.flags = f.flags[len(f.flags)-300:]
	}
	x[len(Signals)] = f32(float64(count(f.flags, 60)) / 60)
	x[len(Signals)+1] = f32(float64(count(f.flags, 300)) / 300)
	if captureOpen {
		x[len(Signals)+2] = 1
	}
	x[len(Signals)+3] = min(sinceChangeS, captureStateCapS) / captureStateCapS
	return x
}

func count(flags []bool, last int) int {
	n := 0
	for _, f := range flags[max(0, len(flags)-last):] {
		if f {
			n++
		}
	}
	return n
}
