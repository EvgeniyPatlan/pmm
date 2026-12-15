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

// Sign is a ratio limit on the signal at Index.
type Sign struct {
	Index int
	Limit float64
}

// RuleParams scale the sign limits; two signs held Hold seconds, or one held Confirm seconds, fire.
type RuleParams struct {
	Scale         float64
	Hold, Confirm int
}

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

// Thresholds are the ratio limits per signal; 0 for a signal with no rule.
func Thresholds(signs []Sign, p RuleParams, n int) []float64 {
	out := make([]float64, n)
	for _, s := range signs {
		out[s.Index] = s.Limit * p.Scale
	}
	return out
}
