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

import (
	"math"
	"testing"

	"github.com/stretchr/testify/assert"
)

func TestScoreLogsOnlyTheSignalColumns(t *testing.T) {
	c := Classifier{W: []float64{1, 0, 0, 0, 1, 0}, Cut: 0.5}
	got := c.Score([]float64{1, 1, 0, 0, 2, 0})
	assert.InDelta(t, 1/(1+math.Exp(-2)), got, 1e-12, "column 4 enters raw, column 0 as a log")
}
