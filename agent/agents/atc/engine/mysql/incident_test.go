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
	"testing"

	"github.com/stretchr/testify/assert"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// TestFloorsKeepLabIncidents replays the golden lab hour through the gated decision: every episode the
// round-3 rules fired on still fires, at most 10 s later.
func TestFloorsKeepLabIncidents(t *testing.T) {
	g := loadGolden(t)
	e := New()
	n := len(e.Signals())
	normals, feats, d := detect.NewNormals(n), detect.NewFeatures(n), e.NewDetector(e.Rules())
	gated := make([]bool, len(g.Rows))
	for k, row := range g.Rows {
		x := feats.Row(row.T, normals.Ratios(row.T, row.Values), false, goldenSinceChangeS)
		gated[k], _ = d.Decide(x, row.Values, sample.Sample{})
	}
	episodes := 0
	for k := 0; k < len(g.Rows); k++ {
		if !g.Rows[k].Rules || (k > 0 && g.Rows[k-1].Rules) {
			continue
		}
		episodes++
		hit := false
		for j := max(0, k-15); j <= min(k+10, len(g.Rows)-1); j++ {
			hit = hit || gated[j]
		}
		assert.True(t, hit, "lab episode starting at row %d lost", k)
	}
	assert.Equal(t, 23, episodes)
}
