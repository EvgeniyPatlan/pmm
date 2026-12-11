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

// Package record keeps the last 60 s of samples of one service in memory, for explanation (spec 7.4).
package record

import (
	"sync"

	"github.com/percona/pmm/agent/agents/atc/sampler"
)

// Record is a rolling in-memory record; it is safe for concurrent use.
type Record struct {
	windowS  float64
	maxBytes int

	mu      sync.Mutex
	samples []sampler.Sample
	sizes   []int
	bytes   int
}

// New returns a record that keeps windowS seconds and at most maxBytes, dropping the oldest first.
func New(windowS float64, maxBytes int) *Record {
	return &Record{windowS: windowS, maxBytes: maxBytes}
}

// Add appends a sample and drops what is too old or over the size limit.
func (r *Record) Add(s sampler.Sample) {
	r.mu.Lock()
	defer r.mu.Unlock()
	size := sizeOf(s)
	r.samples = append(r.samples, s)
	r.sizes = append(r.sizes, size)
	r.bytes += size
	for len(r.samples) > 0 && (s.Time-r.samples[0].Time > r.windowS || r.bytes > r.maxBytes) {
		r.bytes -= r.sizes[0]
		r.samples, r.sizes = r.samples[1:], r.sizes[1:]
	}
}

// Window returns the samples with from <= Time <= to, oldest first.
func (r *Record) Window(from, to float64) []sampler.Sample {
	r.mu.Lock()
	defer r.mu.Unlock()
	var out []sampler.Sample
	for _, s := range r.samples {
		if s.Time >= from && s.Time <= to {
			out = append(out, s)
		}
	}
	return out
}

// Bytes is the estimated size of the kept samples.
func (r *Record) Bytes() int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.bytes
}

func sizeOf(s sampler.Sample) int {
	n := 512 + 48*(len(s.Status)+len(s.Rates)) + 32*len(s.LockPairs)
	for _, e := range s.Errors {
		n += len(e) + 16
	}
	for _, x := range s.Sessions {
		n += 96 + len(x.User) + len(x.Host) + len(x.Command) + len(x.State) + len(x.Digest) + len(x.DigestText)
	}
	for _, b := range s.Blockers {
		n += 48 + len(b.Digest) + len(b.DigestText)
	}
	for _, d := range s.Digests {
		n += 64 + len(d.Schema) + len(d.Digest) + len(d.Text)
	}
	return n
}
