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

package mysql

import (
	"testing"

	"github.com/stretchr/testify/assert"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

func TestTypeOf(t *testing.T) {
	base := func() sample.Sample {
		return sample.Sample{DB: &sampler.Status{Status: map[string]float64{"Threads_running": 2, "Threads_connected": 20, "Innodb_row_lock_current_waits": 0}}, MaxConnections: 151}
	}
	f := func(v float64) *float64 { return &v }

	s, r := base(), ones(len(signals))
	my(&s).Status["Innodb_row_lock_current_waits"] = 5
	r[signalIndex("Innodb_row_lock_current_waits")] = 6
	assert.Equal(t, scrape.Locks, typeOf(s, r, detect.DiskWrite{}))

	s, r = base(), ones(len(signals))
	my(&s).Status["Threads_connected"] = 140
	assert.Equal(t, scrape.Connections, typeOf(s, r, detect.DiskWrite{}))
	s, r = base(), ones(len(signals))
	r[signalIndex("Aborted_connects")] = 8
	assert.Equal(t, scrape.Connections, typeOf(s, r, detect.DiskWrite{}))
	s, r = base(), ones(len(signals))
	my(&s).Status["Threads_connected"] = 35
	r[signalIndex("Threads_connected")] = 11.7
	assert.Equal(t, scrape.Unknown, typeOf(s, r, detect.DiskWrite{}), "35 connections from an idle normal")
	my(&s).Status["Threads_connected"] = 60
	assert.Equal(t, scrape.Connections, typeOf(s, r, detect.DiskWrite{}))

	s, r = base(), ones(len(signals))
	s.Host = &sample.Host{DiskBusy: f(0.95)}
	assert.Equal(t, scrape.Disk, typeOf(s, r, detect.DiskWrite{}))

	s, r = base(), ones(len(signals))
	my(&s).Rates = map[string]*float64{"Innodb_rows_read": f(90000), "Questions": f(500)}
	r[signalIndex("Innodb_rows_read")] = 4.5
	assert.Equal(t, scrape.QueryPlan, typeOf(s, r, detect.DiskWrite{}))
	my(&s).Rates["Innodb_rows_read"] = f(40000)
	assert.Equal(t, scrape.Unknown, typeOf(s, r, detect.DiskWrite{}), "80 rows per question is no plan problem")
	my(&s).Rates["Innodb_rows_read"] = f(90000)
	r[signalIndex("Questions")] = 4.5
	assert.Equal(t, scrape.Unknown, typeOf(s, r, detect.DiskWrite{}), "more rows because more questions")

	s, r = base(), ones(len(signals))
	my(&s).Replication = &sampler.Replication{IORunning: "Yes", SQLRunning: "Yes", LagSeconds: f(120)}
	assert.Equal(t, scrape.Replication, typeOf(s, r, detect.DiskWrite{}))
	my(&s).Replication = &sampler.Replication{IORunning: "No", SQLRunning: "Yes"}
	assert.Equal(t, scrape.Replication, typeOf(s, r, detect.DiskWrite{}))

	s, r = base(), ones(len(signals))
	s.Host = &sample.Host{MemAvailableBytes: f(40), MemTotalBytes: f(1000)}
	assert.Equal(t, scrape.Memory, typeOf(s, r, detect.DiskWrite{}))

	s, r = base(), ones(len(signals))
	s.Host = &sample.Host{MemAvailableBytes: f(400), MemTotalBytes: f(1000), DiskBusy: f(0.3)}
	assert.Equal(t, scrape.Unknown, typeOf(s, r, detect.DiskWrite{}))
}

func TestValues(t *testing.T) {
	v := func(f float64) *float64 { return &f }
	s := sample.Sample{DB: &sampler.Status{
		Status: map[string]float64{"Threads_running": 3, "Threads_connected": 9, "Innodb_row_lock_current_waits": 1},
		Rates:  map[string]*float64{"Questions": v(50), "Select_scan": nil},
		P99:    v(0.02),
	}}
	got := values(s)
	assert.InDelta(t, 3.0, *got[signalIndex("Threads_running")], 1e-12)
	assert.InDelta(t, 50.0, *got[signalIndex("Questions")], 1e-12)
	assert.Nil(t, got[signalIndex("Select_scan")])
	assert.Nil(t, got[signalIndex("Innodb_rows_read")])
	assert.InDelta(t, 20.0, *got[signalIndex("p99_ms")], 1e-12)
	for _, x := range values(sample.Sample{}) {
		assert.Nil(t, x)
	}
}

func TestTypeOfSlowDiskWrites(t *testing.T) {
	base := func() sample.Sample {
		return sample.Sample{DB: &sampler.Status{Status: map[string]float64{"Threads_running": 2, "Threads_connected": 20, "Innodb_row_lock_current_waits": 0}}, MaxConnections: 151}
	}
	slow := detect.DiskWrite{Ms: new(5.0), NormalMs: new(0.5)}

	assert.Equal(t, scrape.Disk, typeOf(base(), ones(len(signals)), slow), "10x the normal and 5 ms")
	assert.Equal(t, scrape.Disk, typeOf(base(), ones(len(signals)), detect.DiskWrite{Ms: new(2.0), NormalMs: new(0.5)}), "4x and 2 ms are enough")
	assert.Equal(t, scrape.Unknown, typeOf(base(), ones(len(signals)), detect.DiskWrite{Ms: new(1.9), NormalMs: new(0.2)}), "under 2 ms")
	assert.Equal(t, scrape.Unknown, typeOf(base(), ones(len(signals)), detect.DiskWrite{Ms: new(7.0), NormalMs: new(2.0)}), "under 4x")
	assert.Equal(t, scrape.Unknown, typeOf(base(), ones(len(signals)), detect.DiskWrite{Ms: new(5.0)}), "no normal")
	assert.Equal(t, scrape.Unknown, typeOf(base(), ones(len(signals)), detect.DiskWrite{NormalMs: new(0.5)}), "no reading")
	assert.Equal(t, scrape.Disk, typeOf(base(), ones(len(signals)), detect.DiskWrite{Ms: new(2.5), NormalMs: new(0.0)}), "an idle normal")

	s, r := base(), ones(len(signals))
	my(&s).Status["Innodb_row_lock_current_waits"] = 5
	r[signalIndex("Innodb_row_lock_current_waits")] = 6
	assert.Equal(t, scrape.Locks, typeOf(s, r, slow), "row-lock waits win")

	s, r = base(), ones(len(signals))
	my(&s).Status["Threads_connected"] = 140
	assert.Equal(t, scrape.Connections, typeOf(s, r, slow), "connections near the limit win")

	s, r = base(), ones(len(signals))
	my(&s).Rates = map[string]*float64{"Innodb_rows_read": new(90000.0), "Questions": new(500.0)}
	r[signalIndex("Innodb_rows_read")] = 4.5
	assert.Equal(t, scrape.QueryPlan, typeOf(s, r, slow), "a plan sign wins")

	s = base()
	my(&s).Replication = &sampler.Replication{IORunning: "No", SQLRunning: "Yes"}
	assert.Equal(t, scrape.Replication, typeOf(s, ones(len(signals)), slow), "a stopped replica wins")

	s = base()
	s.Host = &sample.Host{MemAvailableBytes: new(40.0), MemTotalBytes: new(1000.0)}
	assert.Equal(t, scrape.Memory, typeOf(s, ones(len(signals)), slow), "low memory wins: swapping slows the disk")
}

func TestReplicationLagBoundary(t *testing.T) {
	s := sample.Sample{DB: &sampler.Status{Status: map[string]float64{"Threads_running": 2, "Threads_connected": 20}}, MaxConnections: 151}
	r := ones(len(signals))
	my(&s).Replication = &sampler.Replication{IORunning: "Yes", SQLRunning: "Yes", LagSeconds: new(59.0)}
	assert.Equal(t, scrape.Unknown, typeOf(s, r, detect.DiskWrite{}), "59 s is under the threshold")
	my(&s).Replication = &sampler.Replication{IORunning: "Yes", SQLRunning: "Yes", LagSeconds: new(61.0)}
	assert.Equal(t, scrape.Replication, typeOf(s, r, detect.DiskWrite{}), "61 s is over the threshold")
}
