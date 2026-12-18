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

package postgresql

import (
	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

const (
	lockRatio         = 2.0
	connectionsRatio  = 2.0
	tempFilesRatio    = 4.0
	replicaLagS       = 60.0
	memAvailableShare = 0.05
)

// kinds are the PostgreSQL incident types in burst-priority order.
var kinds = []scrape.Kind{
	scrape.Locks, scrape.Connections, scrape.LongTransaction, scrape.Disk,
	scrape.QueryPlan, scrape.Replication, scrape.Memory, scrape.Unknown,
}

// typeOf picks the incident type from one sample, its ratios and the disk write latency, first match wins;
// ratios are floored like the rules', a plan needs planMinTuplesPerXact tuples per transaction, and slow disk
// writes type only what no other sign explains.
func typeOf(s sample.Sample, ratios []float64, disk detect.DiskWrite) scrape.Kind {
	vals := values(s)
	db := readings(s)
	a := db.Activity
	floored := floor(ratios, vals)
	ratio := func(name string) float64 { return floored[signalIndex(name)] }
	rep := db.Replication
	switch {
	case a != nil && a.LockWaiters >= 1 && ratio("lock_waiters") > lockRatio:
		return scrape.Locks
	case connectionsFull(db), ratio("connections") > connectionsRatio:
		return scrape.Connections
	case longTransaction(a):
		return scrape.LongTransaction
	case ratio("temp_files_per_s") > tempFilesRatio,
		s.Host != nil && s.Host.DiskBusy != nil && *s.Host.DiskBusy > diskBusy:
		return scrape.Disk
	case planShift(floored, vals):
		return scrape.QueryPlan
	case rep != nil && rep.InRecovery && (!rep.Streaming || (rep.LagS != nil && *rep.LagS > replicaLagS)):
		return scrape.Replication
	case s.Host != nil && s.Host.MemAvailableBytes != nil && s.Host.MemTotalBytes != nil && *s.Host.MemTotalBytes > 0 &&
		*s.Host.MemAvailableBytes / *s.Host.MemTotalBytes < memAvailableShare:
		return scrape.Memory
	case disk.Slow():
		return scrape.Disk
	}
	return scrape.Unknown
}
