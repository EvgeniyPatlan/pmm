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
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

// collectors are the postgres_exporter collectors a burst reads per incident type; postgres is always first, and
// exporter is where PMM's postgres_exporter reports pg_stat_activity_count and pg_stat_activity_max_tx_duration.
var collectors = map[scrape.Kind][]string{
	scrape.Locks:           {"postgres", "exporter", "custom_query.hr"},
	scrape.Connections:     {"postgres", "exporter", "custom_query.hr"},
	scrape.LongTransaction: {"postgres", "exporter", "custom_query.hr"},
	scrape.Disk:            {"postgres"},
	scrape.QueryPlan:       {"postgres", "custom_query.mr"},
	scrape.Replication:     {"postgres"},
	scrape.Memory:          {"postgres"},
	scrape.Unknown:         {"postgres", "exporter", "custom_query.hr"},
}

// intervalS is the burst scrape interval per incident type, in seconds.
var intervalS = map[scrape.Kind]int{
	scrape.Locks: 2, scrape.Connections: 2, scrape.LongTransaction: 2, scrape.Disk: 2, scrape.QueryPlan: 10,
	scrape.Replication: 2, scrape.Memory: 10, scrape.Unknown: 5,
}

// targets returns one Target per postgres_exporter Agent in PMM's scrape config.
func targets(scrapeCfg string) ([]scrape.Target, error) {
	return scrape.ExporterTargets(scrapeCfg, "postgres_exporter")
}
