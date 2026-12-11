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

	"github.com/stretchr/testify/assert"

	"github.com/percona/pmm/agent/agents/atc/sampler"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

func ix(name string) int {
	for i, s := range Signals {
		if s == name {
			return i
		}
	}
	panic(name)
}

func ones() [len(Signals)]float64 {
	var r [len(Signals)]float64
	for i := range r {
		r[i] = 1
	}
	return r
}

func TestTypeOf(t *testing.T) {
	base := func() sampler.Sample {
		return sampler.Sample{Status: map[string]float64{"Threads_running": 2, "Threads_connected": 20, "Innodb_row_lock_current_waits": 0}, MaxConnections: 151}
	}
	f := func(v float64) *float64 { return &v }

	s, r := base(), ones()
	s.Status["Innodb_row_lock_current_waits"] = 5
	r[ix("Innodb_row_lock_current_waits")] = 6
	assert.Equal(t, scrape.Locks, TypeOf(s, r))

	s, r = base(), ones()
	s.Status["Threads_connected"] = 140
	assert.Equal(t, scrape.Connections, TypeOf(s, r))
	s, r = base(), ones()
	r[ix("Aborted_connects")] = 8
	assert.Equal(t, scrape.Connections, TypeOf(s, r))
	s, r = base(), ones()
	s.Status["Threads_connected"] = 35
	r[ix("Threads_connected")] = 11.7
	assert.Equal(t, scrape.Unknown, TypeOf(s, r), "35 connections from an idle normal")
	s.Status["Threads_connected"] = 60
	assert.Equal(t, scrape.Connections, TypeOf(s, r))

	s, r = base(), ones()
	s.Host = &sampler.Host{DiskBusy: f(0.95)}
	assert.Equal(t, scrape.Disk, TypeOf(s, r))

	s, r = base(), ones()
	s.Rates = map[string]*float64{"Innodb_rows_read": f(90000), "Questions": f(500)}
	r[ix("Innodb_rows_read")] = 4.5
	assert.Equal(t, scrape.QueryPlan, TypeOf(s, r))
	s.Rates["Innodb_rows_read"] = f(40000)
	assert.Equal(t, scrape.Unknown, TypeOf(s, r), "80 rows per question is no plan problem")
	s.Rates["Innodb_rows_read"] = f(90000)
	r[ix("Questions")] = 4.5
	assert.Equal(t, scrape.Unknown, TypeOf(s, r), "more rows because more questions")

	s, r = base(), ones()
	s.Replication = &sampler.Replication{IORunning: "Yes", SQLRunning: "Yes", LagSeconds: f(120)}
	assert.Equal(t, scrape.Replication, TypeOf(s, r))
	s.Replication = &sampler.Replication{IORunning: "No", SQLRunning: "Yes"}
	assert.Equal(t, scrape.Replication, TypeOf(s, r))

	s, r = base(), ones()
	s.Host = &sampler.Host{MemAvailableBytes: f(40), MemTotalBytes: f(1000)}
	assert.Equal(t, scrape.Memory, TypeOf(s, r))

	s, r = base(), ones()
	s.Host = &sampler.Host{MemAvailableBytes: f(400), MemTotalBytes: f(1000), DiskBusy: f(0.3)}
	assert.Equal(t, scrape.Unknown, TypeOf(s, r))
}

func TestValues(t *testing.T) {
	v := func(f float64) *float64 { return &f }
	s := sampler.Sample{
		Status: map[string]float64{"Threads_running": 3, "Threads_connected": 9, "Innodb_row_lock_current_waits": 1},
		Rates:  map[string]*float64{"Questions": v(50), "Select_scan": nil},
		P99:    v(0.02),
	}
	got := Values(s)
	assert.InDelta(t, 3.0, *got[ix("Threads_running")], 1e-12)
	assert.InDelta(t, 50.0, *got[ix("Questions")], 1e-12)
	assert.Nil(t, got[ix("Select_scan")])
	assert.Nil(t, got[ix("Innodb_rows_read")])
	assert.InDelta(t, 20.0, *got[ix("p99_ms")], 1e-12)
	for _, x := range Values(sampler.Sample{}) {
		assert.Nil(t, x)
	}
}
