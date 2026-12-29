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

package sampler

import "strings"

// Counters are the pg_stat_database sums, over all databases, that are turned into per-second rates.
var Counters = []string{"xact", "blks_read", "tup_returned", "temp_files", "deadlocks_conflicts"}

// queries holds the statements the sampler runs every time with the same text; none reads a query text.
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
		`current_setting('superuser_reserved_connections')::int + ` +
		`coalesce((SELECT setting::int FROM pg_settings WHERE name = 'reserved_connections'), 0) AS reserved, ` +
		`current_setting('server_version_num')::int AS server_version_num`,
	"replication": `SELECT pg_is_in_recovery() AS in_recovery, (SELECT status FROM pg_stat_wal_receiver) AS receiver_status,
       CASE WHEN pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn() THEN 0
            ELSE extract(epoch FROM now() - pg_last_xact_replay_timestamp()) END AS lag_s,
       coalesce((SELECT setting::float8 / 1000 FROM pg_settings WHERE name = 'recovery_min_apply_delay'), 0) AS apply_delay_s,
       (SELECT setting FROM pg_settings WHERE name = 'primary_conninfo') IS DISTINCT FROM '' AS receiver_expected`,
}

// statementsQuery reads the top 50 query ids by total time over all other users and databases; the text is normalized.
const statementsQuery = `SELECT queryid, min(query) AS query, sum(calls) AS calls, sum(total_exec_time) AS total_exec_time,
       sum(rows) AS rows
FROM pg_stat_statements
WHERE userid <> (SELECT oid FROM pg_roles WHERE rolname = current_user)
GROUP BY queryid ORDER BY total_exec_time DESC LIMIT 50`

// queryIDVersion is the first major version whose pg_stat_activity has query_id.
const queryIDVersion = 14

// locksQuery returns the lock waits query for a server of the given major version; query_id is selected from 14.
func locksQuery(version int) string {
	ids := ""
	if version >= queryIDVersion {
		ids = " w.query_id AS waiting_query_id, b.query_id AS blocking_query_id,"
	}
	return strings.Join([]string{
		"SELECT w.pid AS waiting_pid, bp.pid AS blocking_pid," + ids,
		"       b.state AS blocking_state, extract(epoch FROM now() - w.query_start) AS wait_s,",
		"       extract(epoch FROM now() - b.xact_start) AS blocking_xact_age_s",
		"FROM pg_stat_activity w",
		"CROSS JOIN LATERAL unnest(pg_blocking_pids(w.pid)) AS bp(pid)",
		"LEFT JOIN pg_stat_activity b ON b.pid = bp.pid",
		"WHERE w.wait_event_type = 'Lock' AND w.backend_type = 'client backend' AND w.usename <> current_user",
		"LIMIT 100",
	}, "\n")
}
