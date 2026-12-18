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

package sampler

// Counters are the pg_stat_database sums, over all databases, that are turned into per-second rates.
var Counters = []string{"xact", "blks_read", "tup_returned", "temp_files", "deadlocks_conflicts"}

// queries holds every statement the sampler runs; none reads pg_stat_activity.query.
// The activity counts leave out this session and every session of the sampler's user; client_backends counts them all.
var queries = map[string]string{
	"activity": `SELECT count(*) FILTER (WHERE state = 'active') AS active,
       count(*) AS total,
       count(*) FILTER (WHERE wait_event_type = 'Lock') AS lock_waiters,
       count(*) FILTER (WHERE state IN ('idle in transaction', 'idle in transaction (aborted)')) AS idle_in_xact,
       extract(epoch FROM now() - min(xact_start)) AS oldest_xact_age_s,
       (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend') AS client_backends
FROM pg_stat_activity
WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() AND usename <> current_user`,
	"database": `SELECT sum(xact_commit + xact_rollback) AS xact, sum(blks_read) AS blks_read, sum(tup_returned) AS tup_returned,
       sum(temp_files) AS temp_files, sum(deadlocks + conflicts) AS deadlocks_conflicts
FROM pg_stat_database`,
	"settings": `SELECT current_setting('max_connections')::int AS max_connections, ` +
		`current_setting('superuser_reserved_connections')::int AS reserved`,
}
