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

	"github.com/percona/pmm/agent/agents/atc/scrape"
)

// feed observes kind for n seconds from sec and returns the seconds at which a new type was confirmed.
func feed(r *Retyper, t0 time.Time, sec, n int, firing bool, kind scrape.Kind) []int {
	var out []int
	for i := sec; i < sec+n; i++ {
		if r.Observe(t0.Add(time.Duration(i)*time.Second), firing, kind) {
			out = append(out, i)
		}
	}
	return out
}

func TestRetypeNeedsConfirm(t *testing.T) {
	t0 := time.Unix(1_800_000_000, 0)
	r := NewRetyper()
	r.Reset(t0, scrape.Connections)
	assert.Empty(t, feed(r, t0, 1, 200, true, scrape.Connections), "the same type never retypes")
	assert.Empty(t, feed(r, t0, 201, 30, true, scrape.Unknown), "unknown is not a clear type")
	assert.Empty(t, feed(r, t0, 231, 30, false, scrape.Locks), "a new type counts only while the rules fire")
	assert.Empty(t, feed(r, t0, 261, RetypeConfirm-1, true, scrape.Locks), "a blip shorter than the confirm")
	assert.Empty(t, feed(r, t0, 261+RetypeConfirm-1, 1, true, scrape.Connections))
	assert.Empty(t, feed(r, t0, 261+RetypeConfirm, RetypeConfirm-1, true, scrape.Locks), "the run restarts after a break")
	got := feed(r, t0, 261+2*RetypeConfirm-1, 5, true, scrape.Locks)
	require.Equal(t, []int{261 + 2*RetypeConfirm - 1}, got, "confirmed once, then the new type is current")

	r.Reset(t0, scrape.Connections)
	got = feed(r, t0, 1, 120, true, scrape.Locks)
	require.NotEmpty(t, got)
	assert.Equal(t, int(retypeMinAge/time.Second), got[0], "no new type before the incident is %s old", retypeMinAge)
}

func TestTrackerSplit(t *testing.T) {
	t0 := time.Unix(1_800_000_000, 0)
	tr := NewTracker("db1")
	first := tr.Update(t0, true)
	require.NotNil(t, first)
	_, changed := tr.Open()
	at := t0.Add(90 * time.Second)
	end, start, ok := tr.Split(at)
	require.True(t, ok)
	assert.Equal(t, Event{Kind: EventEnd, ID: first.ID, At: at}, end)
	assert.Equal(t, EventStart, start.Kind)
	assert.Equal(t, at, start.At)
	assert.NotEqual(t, first.ID, start.ID)
	open, changedNow := tr.Open()
	assert.True(t, open)
	assert.Equal(t, changed, changedNow, "the capture stayed open")
	var last *Event
	for i := 91; i < 200 && last == nil; i++ {
		last = tr.Update(t0.Add(time.Duration(i)*time.Second), false)
	}
	require.NotNil(t, last)
	assert.Equal(t, start.ID, last.ID)
	assert.Equal(t, t0.Add(151*time.Second), last.At, "ends 60 s after the split, its last firing second")
}

func TestRetypeFromUnknownSkipsMinAge(t *testing.T) {
	t0 := time.Unix(1_800_000_000, 0)
	r := NewRetyper()
	r.Reset(t0, scrape.Unknown)
	got := feed(r, t0, 1, 30, true, scrape.Locks)
	assert.Equal(t, []int{RetypeConfirm}, got, "an untyped incident takes the first confirmed type at once")
}

func TestSplitKeepsCaptureCap(t *testing.T) {
	t0 := time.Unix(1_800_000_000, 0)
	tr := NewTracker("db1")
	require.NotNil(t, tr.Update(t0, true))
	tr.Split(t0.Add(20 * time.Minute))
	var end *Event
	sec := 20*60 + 1
	for ; end == nil && sec < 3600; sec++ {
		end = tr.Update(t0.Add(time.Duration(sec)*time.Second), true)
	}
	require.NotNil(t, end)
	assert.Equal(t, t0.Add(maxCapture), end.At, "a split does not extend the capture past %s", maxCapture)
}

func TestSplitsPerCaptureAreCapped(t *testing.T) {
	t0 := time.Unix(1_800_000_000, 0)
	tr := NewTracker("db1")
	first := tr.Update(t0, true)
	require.NotNil(t, first)
	id := first.ID
	for i := 1; i <= maxSplits; i++ {
		end, next, ok := tr.Split(t0.Add(time.Duration(i) * time.Minute))
		require.True(t, ok, "split %d", i)
		assert.Equal(t, id, end.ID)
		id = next.ID
	}
	_, _, ok := tr.Split(t0.Add(10 * time.Minute))
	assert.False(t, ok, "no more than %d splits in one capture", maxSplits)
	open, _ := tr.Open()
	require.True(t, open)
	require.NotNil(t, tr.Update(t0.Add(12*time.Minute), false))
	require.NotNil(t, tr.Update(t0.Add(13*time.Minute), true), "a new capture")
	_, _, ok = tr.Split(t0.Add(14 * time.Minute))
	assert.True(t, ok, "the cap is per capture")
}
