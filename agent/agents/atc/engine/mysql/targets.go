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

package mysql

import (
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

// collectors are the mysqld_exporter collectors a burst reads per incident type; global_status is always first.
var collectors = map[scrape.Kind][]string{
	scrape.Locks:       {"global_status", "info_schema.processlist", "engine_innodb_status", "perf_schema.eventswaits"},
	scrape.Connections: {"global_status", "info_schema.processlist"},
	scrape.Disk:        {"global_status", "perf_schema.file_events", "perf_schema.eventswaits", "engine_innodb_status"},
	scrape.QueryPlan:   {"global_status", "perf_schema.eventsstatements"},
	scrape.Replication: {"global_status", "slave_status"},
	scrape.Memory:      {"global_status", "perf_schema.memory_events"},
	scrape.Unknown:     {"global_status", "info_schema.processlist", "engine_innodb_status"},
}

// Burst scrape intervals in seconds: fast for incidents that move quickly, slow for plan and memory reads.
const (
	fastIntervalS   = 2
	mediumIntervalS = 5
	slowIntervalS   = 10
)

// intervalS is the burst scrape interval per incident type, in seconds.
var intervalS = map[scrape.Kind]int{
	scrape.Locks: fastIntervalS, scrape.Connections: fastIntervalS, scrape.Disk: fastIntervalS, scrape.QueryPlan: slowIntervalS,
	scrape.Replication: fastIntervalS, scrape.Memory: slowIntervalS, scrape.Unknown: mediumIntervalS,
}

// targets returns one Target per mysqld_exporter Agent in PMM's scrape config.
func targets(scrapeCfg string) ([]scrape.Target, error) {
	return scrape.ExporterTargets(scrapeCfg, "mysqld_exporter")
}
