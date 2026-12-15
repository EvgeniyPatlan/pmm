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
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// DiskWriteSignal names the disk write latency in the metrics; it types incidents and is never a classifier input.
const DiskWriteSignal = "disk_write_latency"

const (
	diskWriteSlowX       = 4.0
	diskWriteSlowMs      = 2.0
	diskWriteNormalMinMs = 0.1
	// diskFreshS is how long a host reading stays current.
	diskFreshS = 10.0
)

// DiskWrite is the host's current disk write latency and its normal, in ms; a field is nil when unknown.
type DiskWrite struct {
	Ms, NormalMs *float64
}

// Ratio returns the latency over its normal, floored at 0.1 ms; 1 when either is missing.
func (d DiskWrite) Ratio() float64 {
	if d.Ms == nil || d.NormalMs == nil {
		return 1
	}
	return *d.Ms / max(*d.NormalMs, diskWriteNormalMinMs)
}

// Slow reports whether writes take at least 4 times their normal and at least 2 ms.
func (d DiskWrite) Slow() bool {
	return d.Ms != nil && *d.Ms >= diskWriteSlowMs && d.Ratio() >= diskWriteSlowX
}

// DiskWrites keeps the disk write latency's trailing 10-minute median, recomputed every 10 s, and its latest reading.
type DiskWrites struct {
	hist   []point
	normal *float64
	at     *float64
	last   *point
}

// NewDiskWrites returns disk write latency with no history.
func NewDiskWrites() *DiskWrites {
	return &DiskWrites{}
}

// Observe takes one sample and returns the latest reading, while at most 10 s old, with the normal.
func (d *DiskWrites) Observe(s sample.Sample) DiskWrite {
	if d.at == nil || s.Time-*d.at >= recomputeS {
		d.at = new(s.Time)
		d.hist = trailing(d.hist, s.Time)
		if len(d.hist) > 0 {
			d.normal = new(median(d.hist))
		}
	}
	if s.Host != nil {
		d.last = nil
		if s.Host.DiskWriteLatencyMs != nil {
			d.last = &point{s.Time, *s.Host.DiskWriteLatencyMs}
			d.hist = append(d.hist, *d.last)
			if d.normal == nil {
				d.normal = new(d.last.v)
			}
		}
	}
	out := DiskWrite{NormalMs: d.normal}
	if d.last != nil && s.Time-d.last.t <= diskFreshS {
		out.Ms = new(d.last.v)
	}
	return out
}
