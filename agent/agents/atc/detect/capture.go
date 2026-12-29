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
	"fmt"
	"time"

	"github.com/percona/pmm/agent/agents/atc/scrape"
)

// Event kinds.
const (
	EventStart = "start"
	EventEnd   = "end"
)

const (
	quietToEnd = 60 * time.Second
	// maxCapture caps a capture from its first incident's start; splits do not extend it.
	maxCapture = 30 * time.Minute
	// maxSplits is how many times one capture may change its incident type.
	maxSplits = 3
)

// Event is a capture starting or ending; the caller fills Type and Reason.
type Event struct {
	Kind   string
	ID     string
	At     time.Time
	Type   scrape.Kind
	Reason string
	// Trigger names what started the capture: rules, model or both.
	Trigger string
}

// Tracker opens and closes the captures of one service.
type Tracker struct {
	service  string
	id       string
	start    time.Time // of the capture, for maxCapture; a split does not move it
	lastFire time.Time
	changed  time.Time
	splits   int
}

// NewTracker returns a tracker with no open capture.
func NewTracker(service string) *Tracker {
	return &Tracker{service: service}
}

// Open reports whether a capture is open, and since when the open state last changed.
func (t *Tracker) Open() (bool, time.Time) {
	return t.id != "", t.changed
}

// Update records one decision; a capture ends after 60 s with no firing, or after 30 minutes.
func (t *Tracker) Update(at time.Time, firing bool) *Event {
	if t.id == "" {
		if !firing {
			return nil
		}
		t.id = fmt.Sprintf("%s-%d", t.service, at.Unix())
		t.start, t.lastFire, t.changed, t.splits = at, at, at, 0
		return &Event{Kind: EventStart, ID: t.id, At: at}
	}
	if firing {
		t.lastFire = at
	}
	if at.Sub(t.lastFire) <= quietToEnd && at.Sub(t.start) < maxCapture {
		return nil
	}
	ev := &Event{Kind: EventEnd, ID: t.id, At: at}
	t.id, t.changed = "", at
	return ev
}

// Split ends the open capture's incident and opens the next one at at, for a new incident type;
// the capture stays open, so its open state and its maxCapture deadline do not change.
// It reports false, and changes nothing, once the capture has split maxSplits times.
func (t *Tracker) Split(at time.Time) (Event, Event, bool) {
	if t.splits >= maxSplits {
		return Event{}, Event{}, false
	}
	end := Event{Kind: EventEnd, ID: t.id, At: at}
	t.id = fmt.Sprintf("%s-%d", t.service, at.Unix())
	t.lastFire = at
	t.splits++
	return end, Event{Kind: EventStart, ID: t.id, At: at}, true
}
