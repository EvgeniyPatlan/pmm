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
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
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

func my(s *sample.Sample) *sampler.Status {
	st := sampler.Of(*s)
	if st == nil {
		st = &sampler.Status{}
		s.DB = st
	}
	return st
}

func TestTypeOf(t *testing.T) {
	base := func() sample.Sample {
		return sample.Sample{DB: &sampler.Status{Status: map[string]float64{"Threads_running": 2, "Threads_connected": 20, "Innodb_row_lock_current_waits": 0}}, MaxConnections: 151}
	}
	f := func(v float64) *float64 { return &v }

	s, r := base(), ones()
	my(&s).Status["Innodb_row_lock_current_waits"] = 5
	r[ix("Innodb_row_lock_current_waits")] = 6
	assert.Equal(t, scrape.Locks, TypeOf(s, r, DiskWrite{}))

	s, r = base(), ones()
	my(&s).Status["Threads_connected"] = 140
	assert.Equal(t, scrape.Connections, TypeOf(s, r, DiskWrite{}))
	s, r = base(), ones()
	r[ix("Aborted_connects")] = 8
	assert.Equal(t, scrape.Connections, TypeOf(s, r, DiskWrite{}))
	s, r = base(), ones()
	my(&s).Status["Threads_connected"] = 35
	r[ix("Threads_connected")] = 11.7
	assert.Equal(t, scrape.Unknown, TypeOf(s, r, DiskWrite{}), "35 connections from an idle normal")
	my(&s).Status["Threads_connected"] = 60
	assert.Equal(t, scrape.Connections, TypeOf(s, r, DiskWrite{}))

	s, r = base(), ones()
	s.Host = &sample.Host{DiskBusy: f(0.95)}
	assert.Equal(t, scrape.Disk, TypeOf(s, r, DiskWrite{}))

	s, r = base(), ones()
	my(&s).Rates = map[string]*float64{"Innodb_rows_read": f(90000), "Questions": f(500)}
	r[ix("Innodb_rows_read")] = 4.5
	assert.Equal(t, scrape.QueryPlan, TypeOf(s, r, DiskWrite{}))
	my(&s).Rates["Innodb_rows_read"] = f(40000)
	assert.Equal(t, scrape.Unknown, TypeOf(s, r, DiskWrite{}), "80 rows per question is no plan problem")
	my(&s).Rates["Innodb_rows_read"] = f(90000)
	r[ix("Questions")] = 4.5
	assert.Equal(t, scrape.Unknown, TypeOf(s, r, DiskWrite{}), "more rows because more questions")

	s, r = base(), ones()
	my(&s).Replication = &sampler.Replication{IORunning: "Yes", SQLRunning: "Yes", LagSeconds: f(120)}
	assert.Equal(t, scrape.Replication, TypeOf(s, r, DiskWrite{}))
	my(&s).Replication = &sampler.Replication{IORunning: "No", SQLRunning: "Yes"}
	assert.Equal(t, scrape.Replication, TypeOf(s, r, DiskWrite{}))

	s, r = base(), ones()
	s.Host = &sample.Host{MemAvailableBytes: f(40), MemTotalBytes: f(1000)}
	assert.Equal(t, scrape.Memory, TypeOf(s, r, DiskWrite{}))

	s, r = base(), ones()
	s.Host = &sample.Host{MemAvailableBytes: f(400), MemTotalBytes: f(1000), DiskBusy: f(0.3)}
	assert.Equal(t, scrape.Unknown, TypeOf(s, r, DiskWrite{}))
}

func TestValues(t *testing.T) {
	v := func(f float64) *float64 { return &f }
	s := sample.Sample{DB: &sampler.Status{
		Status: map[string]float64{"Threads_running": 3, "Threads_connected": 9, "Innodb_row_lock_current_waits": 1},
		Rates:  map[string]*float64{"Questions": v(50), "Select_scan": nil},
		P99:    v(0.02),
	}}
	got := Values(s)
	assert.InDelta(t, 3.0, *got[ix("Threads_running")], 1e-12)
	assert.InDelta(t, 50.0, *got[ix("Questions")], 1e-12)
	assert.Nil(t, got[ix("Select_scan")])
	assert.Nil(t, got[ix("Innodb_rows_read")])
	assert.InDelta(t, 20.0, *got[ix("p99_ms")], 1e-12)
	for _, x := range Values(sample.Sample{}) {
		assert.Nil(t, x)
	}
}

func TestTypeOfSlowDiskWrites(t *testing.T) {
	base := func() sample.Sample {
		return sample.Sample{DB: &sampler.Status{Status: map[string]float64{"Threads_running": 2, "Threads_connected": 20, "Innodb_row_lock_current_waits": 0}}, MaxConnections: 151}
	}
	slow := DiskWrite{Ms: new(5.0), NormalMs: new(0.5)}

	assert.Equal(t, scrape.Disk, TypeOf(base(), ones(), slow), "10x the normal and 5 ms")
	assert.Equal(t, scrape.Disk, TypeOf(base(), ones(), DiskWrite{Ms: new(2.0), NormalMs: new(0.5)}), "4x and 2 ms are enough")
	assert.Equal(t, scrape.Unknown, TypeOf(base(), ones(), DiskWrite{Ms: new(1.9), NormalMs: new(0.2)}), "under 2 ms")
	assert.Equal(t, scrape.Unknown, TypeOf(base(), ones(), DiskWrite{Ms: new(7.0), NormalMs: new(2.0)}), "under 4x")
	assert.Equal(t, scrape.Unknown, TypeOf(base(), ones(), DiskWrite{Ms: new(5.0)}), "no normal")
	assert.Equal(t, scrape.Unknown, TypeOf(base(), ones(), DiskWrite{NormalMs: new(0.5)}), "no reading")
	assert.Equal(t, scrape.Disk, TypeOf(base(), ones(), DiskWrite{Ms: new(2.5), NormalMs: new(0.0)}), "an idle normal")

	s, r := base(), ones()
	my(&s).Status["Innodb_row_lock_current_waits"] = 5
	r[ix("Innodb_row_lock_current_waits")] = 6
	assert.Equal(t, scrape.Locks, TypeOf(s, r, slow), "row-lock waits win")

	s, r = base(), ones()
	my(&s).Status["Threads_connected"] = 140
	assert.Equal(t, scrape.Connections, TypeOf(s, r, slow), "connections near the limit win")

	s, r = base(), ones()
	my(&s).Rates = map[string]*float64{"Innodb_rows_read": new(90000.0), "Questions": new(500.0)}
	r[ix("Innodb_rows_read")] = 4.5
	assert.Equal(t, scrape.QueryPlan, TypeOf(s, r, slow), "a plan sign wins")

	s = base()
	my(&s).Replication = &sampler.Replication{IORunning: "No", SQLRunning: "Yes"}
	assert.Equal(t, scrape.Replication, TypeOf(s, ones(), slow), "a stopped replica wins")

	s = base()
	s.Host = &sample.Host{MemAvailableBytes: new(40.0), MemTotalBytes: new(1000.0)}
	assert.Equal(t, scrape.Memory, TypeOf(s, ones(), slow), "low memory wins: swapping slows the disk")
}

func TestDiskWriteRatio(t *testing.T) {
	assert.InDelta(t, 10, DiskWrite{Ms: new(5.0), NormalMs: new(0.5)}.Ratio(), 1e-12)
	assert.InDelta(t, 25, DiskWrite{Ms: new(2.5), NormalMs: new(0.0)}.Ratio(), 1e-12, "the normal is floored at 0.1 ms")
	assert.InDelta(t, 1, DiskWrite{Ms: new(5.0)}.Ratio(), 0)
	assert.InDelta(t, 1, DiskWrite{NormalMs: new(0.5)}.Ratio(), 0)
}

func TestDiskWritesNormalAndFreshness(t *testing.T) {
	host := func(t float64, ms *float64) sample.Sample {
		return sample.Sample{Time: t, Host: &sample.Host{DiskWriteLatencyMs: ms}}
	}
	d := NewDiskWrites()
	got := d.Observe(sample.Sample{Time: 0})
	assert.Nil(t, got.Ms)
	assert.Nil(t, got.NormalMs)

	var at float64
	for ; at < 600; at += 5 {
		d.Observe(host(at, new(0.5)))
		d.Observe(sample.Sample{Time: at + 1})
	}
	got = d.Observe(host(at, new(5.0)))
	require.NotNil(t, got.Ms)
	assert.InDelta(t, 5, *got.Ms, 1e-12)
	assert.InDelta(t, 0.5, *got.NormalMs, 1e-12)
	assert.True(t, got.Slow())

	got = d.Observe(sample.Sample{Time: at + 4})
	require.NotNil(t, got.Ms, "a reading stays current between host reads")
	assert.InDelta(t, 5, *got.Ms, 1e-12)
	assert.Nil(t, d.Observe(sample.Sample{Time: at + 11}).Ms, "a reading older than 10 s is stale")

	assert.Nil(t, d.Observe(host(at+15, nil)).Ms, "no writes completed: no reading")

	for k := 1.0; k <= 120; k += 5 {
		d.Observe(host(at+15+k, new(5.0)))
	}
	got = d.Observe(sample.Sample{Time: at + 140})
	assert.InDelta(t, 0.5, *got.NormalMs, 1e-12, "two slow minutes leave the 10-minute median alone")
	for k := 0.0; k < 600; k += 5 {
		d.Observe(host(at+140+k, new(5.0)))
	}
	got = d.Observe(sample.Sample{Time: at + 741})
	assert.InDelta(t, 5, *got.NormalMs, 1e-12, "ten slow minutes become the normal")
}
