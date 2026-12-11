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
	"regexp"
	"slices"
	"strings"
)

const (
	hint = "/*+ MAX_EXECUTION_TIME(200) */"
	psDB = "performance_schema"
	user = "SUBSTRING_INDEX(CURRENT_USER(),'@',1)"
	// maxBlockers bounds the blocking threads whose statements and transaction age are read.
	maxBlockers = 10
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

// Statements that are not the application's work are left out of the digests: reads of the server's own schemas
// (PMM's exporters and this sampler) and transaction control, session settings, SHOW and SELECT @@ statements.
// DIGEST_TEXT is normalized: keywords in upper case, identifiers in backticks.
var (
	internalSchemas = []string{"performance_schema", "information_schema", "mysql", "sys"}
	// internalReads appear in the text of statements reading those schemas; matched without regard to case.
	internalReads = []string{"performance_schema", "information_schema", "`mysql` .", "`sys` ."}
	// controlPrefixes start the text of statements that do no application work; matched without regard to case.
	controlPrefixes = []string{
		"BEGIN", "COMMIT", "ROLLBACK", "START TRANSACTION", "SAVEPOINT", "RELEASE SAVEPOINT",
		"SET ", "SHOW ", "SELECT @@",
	}
	optimizerHint = regexp.MustCompile(`^/\*\+.*?\*/\s*`)
)

// control says whether normalized statement text is transaction control, a setting, SHOW or SELECT @@.
func control(text string) bool {
	t := strings.TrimSpace(text)
	if strings.HasPrefix(strings.ToUpper(t), "SELECT ") {
		t = "SELECT " + optimizerHint.ReplaceAllString(strings.TrimSpace(t[len("SELECT "):]), "")
	}
	for _, p := range controlPrefixes {
		if len(t) >= len(p) && strings.EqualFold(t[:len(p)], p) {
			return true
		}
	}
	return false
}

var (
	writePrefixes = []string{"UPDATE ", "INSERT ", "DELETE ", "REPLACE "}
	lockingReads  = []string{" FOR UPDATE", " FOR SHARE", " LOCK IN SHARE MODE"}
)

// takesLocks says whether normalized statement text takes row locks: a write or a locking read.
func takesLocks(text string) bool {
	upper := strings.ToUpper(strings.TrimSpace(text))
	for _, p := range writePrefixes {
		if strings.HasPrefix(upper, p) {
			return true
		}
	}
	for _, r := range lockingReads {
		if strings.Contains(upper, r) {
			return true
		}
	}
	return false
}

// internal says whether a digest is monitoring or control rather than the application's work.
func internal(schema, text string) bool {
	if slices.Contains(internalSchemas, strings.ToLower(schema)) || control(text) {
		return true
	}
	lower := strings.ToLower(text)
	for _, r := range internalReads {
		if strings.Contains(lower, r) {
			return true
		}
	}
	return false
}

// likeLiteral escapes LIKE wildcards; the patterns hold no quotes or backslashes.
func likeLiteral(s string) string {
	return strings.NewReplacer("_", `\_`, "%", `\%`).Replace(s)
}

// internalFilter is the SQL form of internal, so the digest LIMIT is not spent on rows the sampler drops.
// The Go check stays as well: the column's collation decides whether LIKE ignores case.
func internalFilter() string {
	quoted := make([]string, len(internalSchemas))
	for i, s := range internalSchemas {
		quoted[i] = "'" + s + "'"
	}
	parts := []string{"(SCHEMA_NAME IS NULL OR SCHEMA_NAME NOT IN (" + strings.Join(quoted, ",") + "))"}
	for _, p := range controlPrefixes {
		parts = append(parts, "IFNULL(DIGEST_TEXT, '') NOT LIKE '"+likeLiteral(p)+"%'")
	}
	parts = append(parts, "IFNULL(DIGEST_TEXT, '') NOT LIKE 'SELECT /*+ %*/ @@%'")
	for _, r := range internalReads {
		parts = append(parts, "IFNULL(DIGEST_TEXT, '') NOT LIKE '%"+likeLiteral(r)+"%'")
	}
	return strings.Join(parts, " AND ")
}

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
	// The blocking threads' recent statements, with the event of the transaction each has open, so the last statement
	// of an idle blocker's transaction can be named. history keeps 10 statements a thread by default.
	"blocker_history": fmt.Sprintf("SELECT %s h.THREAD_ID AS thread, h.EVENT_ID AS ev, h.NESTING_EVENT_ID AS nesting, "+
		"h.DIGEST AS digest, h.DIGEST_TEXT AS digest_text, t.EVENT_ID AS trx_event "+
		"FROM (SELECT DISTINCT BLOCKING_THREAD_ID AS thread FROM %s.data_lock_waits LIMIT %d) b "+
		"JOIN %s.events_statements_history h ON h.THREAD_ID = b.thread "+
		"LEFT JOIN %s.events_transactions_current t ON t.THREAD_ID = h.THREAD_ID AND t.STATE = 'ACTIVE' "+
		"WHERE h.DIGEST IS NOT NULL ORDER BY h.THREAD_ID, h.EVENT_ID DESC LIMIT %d", hint, psDB, maxBlockers, psDB, psDB, 10*maxBlockers),
	// How long each blocking transaction has been open; INNODB_TRX needs PROCESS, so it is read on its own.
	"blocker_age": fmt.Sprintf("SELECT %s DISTINCT w.BLOCKING_THREAD_ID AS thread, "+
		"TIMESTAMPDIFF(SECOND, x.trx_started, NOW()) AS age FROM %s.data_lock_waits w "+
		"JOIN information_schema.INNODB_TRX x ON x.trx_id = w.BLOCKING_ENGINE_TRANSACTION_ID LIMIT %d", hint, psDB, maxBlockers),
	"histogram": fmt.Sprintf("SELECT %s BUCKET_TIMER_HIGH AS hi, COUNT_BUCKET AS n "+
		"FROM %s.events_statements_histogram_global WHERE COUNT_BUCKET > 0 ORDER BY BUCKET_NUMBER LIMIT 500", hint, psDB),
	"digests": fmt.Sprintf("SELECT %s SCHEMA_NAME AS db, DIGEST AS digest, DIGEST_TEXT AS text, COUNT_STAR AS n, "+
		"SUM_TIMER_WAIT AS ps FROM %s.events_statements_summary_by_digest "+
		"WHERE DIGEST IS NOT NULL AND %s ORDER BY SUM_TIMER_WAIT DESC LIMIT 50", hint, psDB, internalFilter()),
	"replication": "SHOW REPLICA STATUS",
	"own_time": fmt.Sprintf("SELECT %s SUM(SUM_TIMER_WAIT) AS ps FROM %s.events_statements_summary_by_thread_by_event_name "+
		"WHERE THREAD_ID = ? LIMIT 1", hint, psDB),
	"user_time": fmt.Sprintf("SELECT %s SUM(SUM_TIMER_WAIT) AS ps FROM %s.events_statements_summary_by_user_by_event_name "+
		"WHERE USER = %s LIMIT 1", hint, psDB, user),
}
