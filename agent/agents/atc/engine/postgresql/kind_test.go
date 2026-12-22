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
	"testing"

	"github.com/stretchr/testify/assert"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

func TestTypeOf(t *testing.T) {
	base := func() sample.Sample { return pg(0, sampler.Activity{Active: 2, Total: 20, ClientBackends: 22}) }
	db := func(s sample.Sample) *sampler.Readings { return sampler.Of(s) }
	none := detect.DiskWrite{}

	s, r := base(), ones(len(signals))
	db(s).Activity.LockWaiters = 12
	r[signalIndex("lock_waiters")] = 13
	assert.Equal(t, scrape.Unknown, typeOf(s, r, none), "12 waiters are below the floor")
	db(s).Activity.LockWaiters = 20
	r[signalIndex("lock_waiters")] = 21
	assert.Equal(t, scrape.Locks, typeOf(s, r, none))
	db(s).Activity.LockWaiters = 0
	assert.Equal(t, scrape.Unknown, typeOf(s, r, none), "no lock waiter now")

	s, r = base(), ones(len(signals))
	db(s).Activity.ClientBackends = 80
	assert.Equal(t, scrape.Connections, typeOf(s, r, none), "hard limit share")
	s, r = base(), ones(len(signals))
	db(s).Activity.Total = 60
	r[signalIndex("connections")] = 3
	assert.Equal(t, scrape.Connections, typeOf(s, r, none))
	db(s).Activity.Total = 35
	r[signalIndex("connections")] = 12
	assert.Equal(t, scrape.Unknown, typeOf(s, r, none), "35 connections from an idle normal")

	s, r = base(), ones(len(signals))
	db(s).Activity.IdleInXact = 1
	db(s).Activity.OldestXactAgeS = new(300.0)
	assert.Equal(t, scrape.LongTransaction, typeOf(s, r, none))
	db(s).Activity.OldestXactAgeS = new(299.0)
	assert.Equal(t, scrape.Unknown, typeOf(s, r, none))

	s, r = base(), ones(len(signals))
	r[signalIndex("temp_files_per_s")] = 5
	assert.Equal(t, scrape.Disk, typeOf(s, r, none), "temp files")
	s, r = base(), ones(len(signals))
	s.Host = &sample.Host{DiskBusy: new(0.95)}
	assert.Equal(t, scrape.Disk, typeOf(s, r, none), "disk busy")

	s, r = base(), ones(len(signals))
	db(s).Rates = map[string]*float64{"tup_returned": new(200000.0), "xact": new(100.0)}
	r[signalIndex("tup_returned_per_s")] = 4.5
	assert.Equal(t, scrape.QueryPlan, typeOf(s, r, none))
	db(s).Rates["tup_returned"] = new(90000.0)
	assert.Equal(t, scrape.Unknown, typeOf(s, r, none), "900 tuples per transaction is no plan problem")
	db(s).Rates["tup_returned"] = new(200000.0)
	r[signalIndex("xact_per_s")] = 4.5
	assert.Equal(t, scrape.Unknown, typeOf(s, r, none), "more tuples because more transactions")

	s, r = base(), ones(len(signals))
	db(s).Replication = &sampler.Replication{InRecovery: true, Streaming: true, LagS: new(120.0)}
	assert.Equal(t, scrape.Replication, typeOf(s, r, none))
	db(s).Replication = &sampler.Replication{InRecovery: true, ReceiverExpected: true}
	assert.Equal(t, scrape.Replication, typeOf(s, r, none), "not streaming")
	db(s).Replication = &sampler.Replication{InRecovery: true}
	assert.Equal(t, scrape.Unknown, typeOf(s, r, none), "archive-only standby")
	db(s).Replication = &sampler.Replication{InRecovery: true, Streaming: true, LagS: new(340.0), ApplyDelayS: 300}
	assert.Equal(t, scrape.Unknown, typeOf(s, r, none), "delayed standby")
	db(s).Replication = &sampler.Replication{InRecovery: true, Streaming: true, LagS: new(400.0), ApplyDelayS: 60}
	assert.Equal(t, scrape.Replication, typeOf(s, r, none), "behind the delay")
	db(s).Replication = &sampler.Replication{InRecovery: true, Streaming: true, LagS: new(5.0)}
	assert.Equal(t, scrape.Unknown, typeOf(s, r, none))

	s, r = base(), ones(len(signals))
	s.Host = &sample.Host{MemAvailableBytes: new(40.0), MemTotalBytes: new(1000.0)}
	assert.Equal(t, scrape.Memory, typeOf(s, r, none))

	s, r = base(), ones(len(signals))
	assert.Equal(t, scrape.Disk, typeOf(s, r, detect.DiskWrite{Ms: new(5.0), NormalMs: new(0.5)}), "slow disk writes")

	s, r = base(), ones(len(signals))
	s.Host = &sample.Host{MemAvailableBytes: new(400.0), MemTotalBytes: new(1000.0), DiskBusy: new(0.3)}
	assert.Equal(t, scrape.Unknown, typeOf(s, r, none))
	assert.Equal(t, scrape.Unknown, typeOf(sample.Sample{}, r, none), "no readings")
}

func TestTypeOfOrder(t *testing.T) {
	s := pg(0, sampler.Activity{Active: 2, Total: 20, LockWaiters: 20, IdleInXact: 1, OldestXactAgeS: new(600.0)})
	r := ones(len(signals))
	r[signalIndex("lock_waiters")] = 21
	assert.Equal(t, scrape.Locks, typeOf(s, r, detect.DiskWrite{}), "lock waiters before the long transaction")
}

func TestKinds(t *testing.T) {
	assert.Equal(t, []scrape.Kind{
		scrape.Locks, scrape.Connections, scrape.LongTransaction, scrape.Disk,
		scrape.QueryPlan, scrape.Replication, scrape.Memory, scrape.Unknown,
	}, kinds)
}
