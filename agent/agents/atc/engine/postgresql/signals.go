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

package postgresql

import (
	"slices"

	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// signals are the per-service inputs, in the order the classifier weights use; the first five are gauges.
var signals = []string{
	"active", "connections", "lock_waiters", "idle_in_xact", "oldest_xact_age_s",
	"xact_per_s", "blks_read_per_s", "tup_returned_per_s", "temp_files_per_s", "deadlocks_conflicts_per_s",
	"query_mean_ms",
}

// rateKeys map the rate signals to their sampler rate keys.
var rateKeys = map[string]string{
	"xact_per_s":                "xact",
	"blks_read_per_s":           "blks_read",
	"tup_returned_per_s":        "tup_returned",
	"temp_files_per_s":          "temp_files",
	"deadlocks_conflicts_per_s": "deadlocks_conflicts",
}

const (
	eps        = 1.0
	shareAbove = 2.0
	// meanCarryS is how long the last statement mean time stands in for the seconds between the sampler's 5 s reads.
	meanCarryS = 15.0
)

// values reads the signals from a sample; all are nil when it has no PostgreSQL readings.
func values(s sample.Sample) []*float64 {
	out := make([]*float64, len(signals))
	r := sampler.Of(s)
	if r == nil {
		return out
	}
	a := r.Activity
	if a != nil {
		out[signalIndex("active")] = new(float64(a.Active))
		out[signalIndex("connections")] = new(float64(a.Total))
		out[signalIndex("lock_waiters")] = new(float64(a.LockWaiters))
		out[signalIndex("idle_in_xact")] = new(float64(a.IdleInXact))
		if a.OldestXactAgeS != nil {
			out[signalIndex("oldest_xact_age_s")] = new(*a.OldestXactAgeS)
		}
	}
	for name, key := range rateKeys {
		v := r.Rates[key]
		if v != nil {
			out[signalIndex(name)] = new(*v)
		}
	}
	if r.MeanMs != nil {
		out[signalIndex("query_mean_ms")] = new(*r.MeanMs)
	}
	return out
}

// readings returns the PostgreSQL readings of s, empty when it has none.
func readings(s sample.Sample) *sampler.Readings {
	r := sampler.Of(s)
	if r == nil {
		return &sampler.Readings{}
	}
	return r
}

func signalIndex(name string) int {
	i := slices.Index(signals, name)
	if i < 0 {
		panic("unknown signal " + name)
	}
	return i
}

type point struct{ t, v float64 }

// carry fills the seconds between statement mean time reads with the last read, for at most meanCarryS.
type carry struct {
	mean *float64
	at   float64
}

// values reads the signals like values, with query_mean_ms carried.
func (c *carry) values(s sample.Sample) []*float64 {
	v := values(s)
	i := signalIndex("query_mean_ms")
	switch {
	case v[i] != nil:
		c.mean, c.at = v[i], s.Time
	case sampler.Of(s) != nil && c.mean != nil && s.Time-c.at <= meanCarryS:
		v[i] = new(*c.mean)
	}
	return v
}
