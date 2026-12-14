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
	"math"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func TestLoadClassifierRefusesWrongWeightCount(t *testing.T) {
	_, err := LoadClassifier([]byte(`{"w":[1,2,3],"b":0,"cut":0.5}`), 11)
	require.Error(t, err)
	assert.Contains(t, err.Error(), "3 weights")

	_, err = LoadClassifier([]byte(`{"w":[1,2,3,4,5,6,7],"b":0,"cut":0.5}`), 3)
	require.NoError(t, err)

	_, err = LoadClassifier([]byte(`not json`), 11)
	require.Error(t, err)
}

func TestScoreLogsOnlyTheSignalColumns(t *testing.T) {
	c, err := LoadClassifier([]byte(`{"w":[1,0,0,0,1,0],"b":0,"cut":0.5}`), 2)
	require.NoError(t, err)
	got := c.Score([]float64{1, 1, 0, 0, 2, 0})
	assert.InDelta(t, 1/(1+math.Exp(-2)), got, 1e-12, "column 4 enters raw, column 0 as a log")
}
