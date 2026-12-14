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

package record

import (
	"strings"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

func TestRecordKeepsSixtySeconds(t *testing.T) {
	r := New(60, 16<<20)
	for i := range 70 {
		r.Add(sample.Sample{Time: float64(i)})
	}
	all := r.Window(0, 100)
	require.Len(t, all, 61)
	assert.InDelta(t, 9.0, all[0].Time, 1e-9)
	assert.InDelta(t, 69.0, all[60].Time, 1e-9)
	assert.Len(t, r.Window(60, 64), 5)
}

func TestRecordDropsOldestOverSize(t *testing.T) {
	r := New(60, 16<<20)
	big := strings.Repeat("x", 1<<20)
	for i := range 20 {
		r.Add(sample.Sample{Time: float64(i), DB: &sampler.Status{Digests: []sampler.Digest{{Text: big}}}})
	}
	all := r.Window(0, 100)
	require.NotEmpty(t, all)
	assert.Less(t, len(all), 16)
	assert.InDelta(t, 19.0, all[len(all)-1].Time, 1e-9)
	assert.LessOrEqual(t, r.Bytes(), 16<<20)
}

func TestRecordKeepsTheNewestEvenIfHuge(t *testing.T) {
	r := New(60, 1<<10)
	r.Add(sample.Sample{Time: 1, DB: &sampler.Status{Digests: []sampler.Digest{{Text: strings.Repeat("x", 4<<10)}}}})
	assert.Empty(t, r.Window(0, 10), "a sample over the limit is not kept")
}

func TestRecordCountsBlockerStatements(t *testing.T) {
	r := New(60, 1<<10)
	r.Add(sample.Sample{Time: 1, DB: &sampler.Status{Blockers: []sampler.Blocker{{DigestText: strings.Repeat("x", 4<<10)}}}})
	assert.Empty(t, r.Window(0, 10), "blocker statement text counts toward the size")
}
