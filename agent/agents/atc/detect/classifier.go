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
	_ "embed"
	"encoding/json"
	"fmt"
	"math"
)

//go:embed classifier_round3.json
var classifierRound3 []byte

// Classifier is the round-3 logistic classifier; it runs in shadow and never starts a capture.
type Classifier struct {
	W      []float64 `json:"w"`
	B      float64   `json:"b"`
	Cut    float64   `json:"cut"`
	Source string    `json:"source"`
}

// LoadClassifier parses weights for n signals; the weights are n ratio columns and four feature columns.
func LoadClassifier(data []byte, n int) (Classifier, error) {
	var c Classifier
	err := json.Unmarshal(data, &c)
	if err != nil {
		return Classifier{}, fmt.Errorf("classifier weights: %w", err)
	}
	if len(c.W) != n+4 {
		return Classifier{}, fmt.Errorf("classifier has %d weights, want %d for %d signals", len(c.W), n+4, n)
	}
	return c, nil
}

// Round3Classifier returns the frozen round-3 weights.
func Round3Classifier() Classifier {
	c, err := LoadClassifier(classifierRound3, len(Signals))
	if err != nil {
		panic("embedded classifier: " + err.Error())
	}
	return c
}

// Score is the classifier's probability that a capture should start.
func (c Classifier) Score(x []float64) float64 {
	n := len(c.W) - 4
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
