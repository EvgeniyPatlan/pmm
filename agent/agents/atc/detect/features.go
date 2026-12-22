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

package detect

// Features adds the 60 s and 300 s share of seconds with any signal above 2x normal, and the capture state.
type Features struct {
	n     int
	flags []bool
}

// Feature columns beyond the signal ratios, and the two flag windows in samples.
const (
	extraColumns = 4
	shortWindow  = 60
	longWindow   = 300
)

// NewFeatures returns features with empty history for n signals.
func NewFeatures(n int) *Features {
	return &Features{n: n}
}

// f32 rounds like the lab, which stored features as float32.
func f32(v float64) float64 {
	return float64(float32(v))
}

// Row builds the policy input of n+4 columns: n ratios, two shares, capture open, and time since the capture state changed.
func (f *Features) Row(_ float64, ratios []float64, captureOpen bool, sinceChangeS float64) []float64 {
	x := make([]float64, f.n+extraColumns)
	flag := false
	for i, r := range ratios {
		x[i] = f32(r)
		flag = flag || r > shareAbove
	}
	f.flags = append(f.flags, flag)
	if len(f.flags) > longWindow {
		f.flags = f.flags[len(f.flags)-longWindow:]
	}
	x[f.n] = f32(float64(count(f.flags, shortWindow)) / shortWindow)
	x[f.n+1] = f32(float64(count(f.flags, longWindow)) / longWindow)
	if captureOpen {
		x[f.n+2] = 1
	}
	x[f.n+3] = min(sinceChangeS, captureStateCapS) / captureStateCapS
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
