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
	"time"

	"github.com/percona/pmm/agent/agents/atc/scrape"
)

const (
	// RetypeConfirm is how many consecutive firing seconds a new incident type must hold, like the rules' confirm.
	RetypeConfirm = 10
	// retypeMinAge keeps typed incidents of one capture at least this long, so types cannot flap;
	// an unknown incident takes its first confirmed type without waiting.
	retypeMinAge = 60 * time.Second
)

// Retyper notices a different incident type that holds inside an open capture.
type Retyper struct {
	kind   scrape.Kind
	opened time.Time
	next   scrape.Kind
	runs   int
}

// NewRetyper returns a retyper with no incident.
func NewRetyper() *Retyper {
	return &Retyper{}
}

// Reset starts watching an incident of kind opened at at.
func (r *Retyper) Reset(at time.Time, kind scrape.Kind) {
	r.kind, r.opened, r.next, r.runs = kind, at, "", 0
}

// Observe records one second; it reports true when kind, not unknown, held RetypeConfirm firing seconds
// in a row and the current incident is unknown or at least retypeMinAge old. kind then becomes the current type.
func (r *Retyper) Observe(at time.Time, firing bool, kind scrape.Kind) bool {
	if !firing || kind == r.kind || kind == scrape.Unknown {
		r.next, r.runs = "", 0
		return false
	}
	if kind != r.next {
		r.next, r.runs = kind, 0
	}
	r.runs++
	if r.runs < RetypeConfirm || (r.kind != scrape.Unknown && at.Sub(r.opened) < retypeMinAge) {
		return false
	}
	r.Reset(at, kind)
	return true
}
