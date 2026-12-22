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

import "math"

// Classifier is a logistic classifier over ratio and feature columns; it runs in shadow and never starts a capture.
type Classifier struct {
	W      []float64 `json:"w"`
	B      float64   `json:"b"`
	Cut    float64   `json:"cut"`
	Source string    `json:"source"`
}

// Score is the classifier's probability that a capture should start.
func (c Classifier) Score(x []float64) float64 {
	n := len(c.W) - extraColumns
	z := c.B
	for i, v := range x {
		if i < n {
			v = math.Max(-5, math.Min(5, math.Log(math.Max(v, 1e-3))))
		}
		z += v * c.W[i]
	}
	return 1 / (1 + math.Exp(-z))
}

// Fires reports whether the score is above the cut.
func (c Classifier) Fires(x []float64) bool {
	return c.Score(x) > c.Cut
}
