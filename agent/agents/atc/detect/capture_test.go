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
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func TestCaptureEnds(t *testing.T) {
	t0 := time.Unix(1_800_000_000, 0)
	tr := NewTracker("db1")
	var start, end *Event
	for i := 0; i < 200; i++ {
		ev := tr.Update(t0.Add(time.Duration(i)*time.Second), i < 5)
		if ev != nil && ev.Kind == EventStart {
			start = ev
		}
		if ev != nil && ev.Kind == EventEnd {
			end = ev
			break
		}
	}
	require.NotNil(t, start)
	require.NotNil(t, end)
	assert.Equal(t, t0, start.At)
	assert.Equal(t, t0.Add(65*time.Second), end.At)
	assert.Equal(t, start.ID, end.ID)

	var ids []string
	var first *Event
	tr = NewTracker("db1")
	for i := 0; i <= 3700; i++ {
		ev := tr.Update(t0.Add(time.Duration(i)*time.Second), true)
		if ev == nil {
			continue
		}
		if ev.Kind == EventStart {
			ids = append(ids, ev.ID)
		} else {
			if first == nil {
				first = ev
			}
			assert.Equal(t, ids[len(ids)-1], ev.ID)
		}
	}
	require.NotNil(t, first)
	assert.Equal(t, t0.Add(30*time.Minute), first.At)
	require.GreaterOrEqual(t, len(ids), 2)
	assert.NotEqual(t, ids[0], ids[1])
	assert.NotEqual(t, NewTracker("db1").Update(t0, true).ID, NewTracker("db2").Update(t0, true).ID)
}
