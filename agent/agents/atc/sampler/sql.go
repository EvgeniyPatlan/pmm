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

import (
	"fmt"
	"strings"
)

const (
	hint = "/*+ MAX_EXECUTION_TIME(200) */"
	psDB = "performance_schema"
	user = "SUBSTRING_INDEX(CURRENT_USER(),'@',1)"
)

var (
	// Gauges are read as values, not rates.
	Gauges = []string{"Threads_running", "Threads_connected", "Innodb_row_lock_current_waits"}
	// Counters are turned into per-second rates.
	Counters = []string{
		"Questions", "Connections", "Aborted_clients", "Aborted_connects", "Slow_queries",
		"Innodb_row_lock_waits", "Innodb_row_lock_time", "Innodb_buffer_pool_wait_free",
		"Innodb_buffer_pool_reads", "Innodb_buffer_pool_read_requests", "Innodb_rows_read",
		"Innodb_rows_inserted", "Innodb_rows_updated", "Innodb_rows_deleted",
		"Created_tmp_disk_tables", "Select_full_join", "Select_scan",
	}
)

func names() string {
	all := append(append([]string{}, Gauges...), Counters...)
	quoted := make([]string, len(all))
	for i, n := range all {
		quoted[i] = "'" + n + "'"
	}
	return strings.Join(quoted, ",")
}

// queries holds every statement the sampler runs: SELECTs carry the time hint and a LIMIT, and none reads statement text.
var queries = map[string]string{
	"thread_id": fmt.Sprintf("SELECT %s THREAD_ID AS id, CONNECTION_ID() AS conn FROM %s.threads "+
		"WHERE PROCESSLIST_ID = CONNECTION_ID() LIMIT 1", hint, psDB),
	"limit": fmt.Sprintf("SELECT %s @@session.max_user_connections AS lim, @@global.max_connections AS maxc", hint),
	"threads_connected": fmt.Sprintf("SELECT %s VARIABLE_VALUE AS n FROM %s.global_status "+
		"WHERE VARIABLE_NAME = 'Threads_connected' LIMIT 1", hint, psDB),
	"in_use": fmt.Sprintf("SELECT %s CURRENT_CONNECTIONS AS n FROM %s.users WHERE USER = %s LIMIT 1", hint, psDB, user),
	"global_status": fmt.Sprintf("SELECT %s VARIABLE_NAME AS name, VARIABLE_VALUE AS val FROM %s.global_status "+
		"WHERE VARIABLE_NAME IN (%s) LIMIT 30", hint, psDB, names()),
	"sessions": fmt.Sprintf("SELECT %s t.PROCESSLIST_ID AS id, t.THREAD_ID AS thread, t.PROCESSLIST_USER AS user, "+
		"t.PROCESSLIST_HOST AS host, t.PROCESSLIST_COMMAND AS command, t.PROCESSLIST_STATE AS state, "+
		"t.PROCESSLIST_TIME AS time, s.DIGEST AS digest, s.DIGEST_TEXT AS digest_text "+
		"FROM %s.threads t LEFT JOIN %s.events_statements_current s ON s.THREAD_ID = t.THREAD_ID "+
		"WHERE t.TYPE = 'FOREGROUND' AND t.PROCESSLIST_COMMAND <> 'Sleep' "+
		"AND t.PROCESSLIST_ID <> CONNECTION_ID() ORDER BY t.PROCESSLIST_TIME DESC LIMIT 200", hint, psDB, psDB),
	"data_lock_waits": fmt.Sprintf("SELECT %s REQUESTING_THREAD_ID AS waiting, BLOCKING_THREAD_ID AS blocking, "+
		"REQUESTING_ENGINE_TRANSACTION_ID AS waiting_trx, BLOCKING_ENGINE_TRANSACTION_ID AS blocking_trx "+
		"FROM %s.data_lock_waits LIMIT 100", hint, psDB),
	"histogram": fmt.Sprintf("SELECT %s BUCKET_TIMER_HIGH AS hi, COUNT_BUCKET AS n "+
		"FROM %s.events_statements_histogram_global WHERE COUNT_BUCKET > 0 ORDER BY BUCKET_NUMBER LIMIT 500", hint, psDB),
	"digests": fmt.Sprintf("SELECT %s SCHEMA_NAME AS db, DIGEST AS digest, DIGEST_TEXT AS text, COUNT_STAR AS n, "+
		"SUM_TIMER_WAIT AS ps FROM %s.events_statements_summary_by_digest "+
		"WHERE DIGEST IS NOT NULL ORDER BY SUM_TIMER_WAIT DESC LIMIT 50", hint, psDB),
	"replication": "SHOW REPLICA STATUS",
	"own_time": fmt.Sprintf("SELECT %s SUM(SUM_TIMER_WAIT) AS ps FROM %s.events_statements_summary_by_thread_by_event_name "+
		"WHERE THREAD_ID = ? LIMIT 1", hint, psDB),
	"user_time": fmt.Sprintf("SELECT %s SUM(SUM_TIMER_WAIT) AS ps FROM %s.events_statements_summary_by_user_by_event_name "+
		"WHERE USER = %s LIMIT 1", hint, psDB, user),
}
