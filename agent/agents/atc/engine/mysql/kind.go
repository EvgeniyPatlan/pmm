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
	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

const (
	lockRatio         = 2.0
	connectedRatio    = 2.0
	abortedRatio      = 4.0
	rowsPerQuestionX  = 4.0
	replicaLagS       = 60.0
	memAvailableShare = 0.05
)

// typeOf picks the incident type from one sample, its ratios and the disk write latency (spec 7.5), first match wins;
// ratios are floored like the rules', a plan needs planMinRowsPerQuestion rows read per question, and slow disk
// writes type only what no other sign explains.
func typeOf(s sample.Sample, ratios []float64, disk detect.DiskWrite) scrape.Kind {
	vals := values(s)
	st := readings(s)
	floored := floor(ratios, vals)
	ratio := func(name string) float64 { return floored[signalIndex(name)] }
	perQ, _ := rowsPerQuestion(vals)
	switch {
	case st.Status["Innodb_row_lock_current_waits"] >= 1 && ratio("Innodb_row_lock_current_waits") > lockRatio:
		return scrape.Locks
	case s.MaxConnections > 0 && st.Status["Threads_connected"] > connectionsShare*float64(s.MaxConnections),
		ratio("Aborted_connects") > abortedRatio, ratio("Threads_connected") > connectedRatio:
		return scrape.Connections
	case s.Host != nil && s.Host.DiskBusy != nil && *s.Host.DiskBusy > diskBusy:
		return scrape.Disk
	case ratio("Innodb_rows_read")/ratio("Questions") >= rowsPerQuestionX && perQ >= planMinRowsPerQuestion:
		return scrape.QueryPlan
	case st.Replication != nil && (st.Replication.IORunning != "Yes" || st.Replication.SQLRunning != "Yes" ||
		(st.Replication.LagSeconds != nil && *st.Replication.LagSeconds > replicaLagS)):
		return scrape.Replication
	case s.Host != nil && s.Host.MemAvailableBytes != nil && s.Host.MemTotalBytes != nil && *s.Host.MemTotalBytes > 0 &&
		*s.Host.MemAvailableBytes / *s.Host.MemTotalBytes < memAvailableShare:
		return scrape.Memory
	case disk.Slow():
		return scrape.Disk
	}
	return scrape.Unknown
}
