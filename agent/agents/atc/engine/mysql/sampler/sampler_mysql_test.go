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
	"context"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/go-sql-driver/mysql"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/sample"
)

func realDialer(t *testing.T) Dialer {
	t.Helper()
	if testing.Short() {
		t.Skip("real MySQL test skipped in short mode")
	}
	dsn := os.Getenv("ATC_TEST_MYSQL_DSN")
	if dsn == "" {
		t.Skip("ATC_TEST_MYSQL_DSN is not set")
	}
	cfg, err := mysql.ParseDSN(dsn)
	require.NoError(t, err)
	cfg.Timeout, cfg.ReadTimeout, cfg.WriteTimeout = 2*time.Second, time.Second, time.Second
	return MySQLDialer(cfg)
}

func TestRealMySQL(t *testing.T) {
	dial := realDialer(t)
	start := time.Now()
	clock := func() float64 { return time.Since(start).Seconds() }
	s := New(dial, clock, "/proc")
	t.Cleanup(s.Close)

	var got []Sample
	for i := range 30 {
		now := float64(i)
		for clock() < now {
			time.Sleep(10 * time.Millisecond)
		}
		smp, ok := s.Sample(t.Context(), clock())
		if ok {
			got = append(got, view(smp))
		}
	}
	require.GreaterOrEqual(t, len(got), 29)
	okCount, p99Set := 0, false
	for _, smp := range got {
		if smp.Status != nil && smp.Status.Status != nil && len(smp.Errors) == 0 {
			okCount++
		}
		p99Set = p99Set || smp.P99 != nil
		assert.Contains(t, []string{ModeNormal, ModeSlow}, smp.Mode)
	}
	assert.GreaterOrEqual(t, okCount, 29, "samples without errors")
	assert.True(t, p99Set, "p99 is set after 5 s")
	assert.Positive(t, s.OwnDBSeconds())
	assert.Positive(t, got[0].MaxConnections)
	var host *sample.Host
	for _, smp := range got {
		if smp.Host != nil {
			host = smp.Host
		}
	}
	require.NotNil(t, host, "host signals every 5 s")
	assert.NotNil(t, host.MemAvailableBytes)
}

func TestRealMySQLHoldsOneConnection(t *testing.T) {
	dial := realDialer(t)
	conn, err := dial(t.Context())
	require.NoError(t, err)
	t.Cleanup(func() { _ = conn.Close() })
	rows, err := conn.Query(t.Context(), queries["thread_id"])
	require.NoError(t, err)
	require.Len(t, rows, 1)
	assert.NotEmpty(t, rows[0]["id"])
}

// testDB creates a private schema on the real server and drops it when the test ends.
func testDB(t *testing.T, dial Dialer) (Conn, string) {
	t.Helper()
	conn, err := dial(t.Context())
	require.NoError(t, err)
	name := fmt.Sprintf("atc_ev_%d_%d", os.Getpid(), time.Now().UnixNano()%1_000_000)
	_, err = conn.Query(t.Context(), "CREATE DATABASE "+name)
	require.NoError(t, err)
	t.Cleanup(func() {
		_, _ = conn.Query(context.Background(), "DROP DATABASE IF EXISTS "+name)
		_ = conn.Close()
	})
	_, err = conn.Query(t.Context(), "CREATE TABLE "+name+".t (id INT PRIMARY KEY, v INT) ENGINE=InnoDB")
	require.NoError(t, err)
	_, err = conn.Query(t.Context(), "INSERT INTO "+name+".t VALUES (1, 0), (2, 0)")
	require.NoError(t, err)
	return conn, name
}

func TestRealMySQLTopDigestsLeaveOutMonitoring(t *testing.T) {
	dial := realDialer(t)
	conn, db := testDB(t, dial)
	for _, q := range []string{
		"SELECT EVENT_NAME, COUNT_STAR FROM performance_schema.events_statements_summary_global_by_event_name LIMIT 1",
		"SELECT COUNT(*) FROM information_schema.INNODB_TRX", "SELECT COUNT(*) FROM mysql.user",
		"SELECT @@version_comment", "SHOW GLOBAL STATUS LIKE 'Uptime'", "BEGIN", "COMMIT", "SET autocommit = 1",
		"SELECT SLEEP(0.8), COUNT(*) AS atc_evidence_marker FROM " + db + ".t",
		"SELECT SLEEP(0.8), COUNT(*) AS atc_evidence_marker FROM " + db + ".t",
	} {
		_, err := conn.Query(t.Context(), q)
		require.NoError(t, err, q)
	}
	s := New(dial, func() float64 { return 0 }, "/proc")
	t.Cleanup(s.Close)
	got, ok := s.Sample(t.Context(), 0)
	require.True(t, ok)
	smp := view(got)
	require.NotEmpty(t, smp.Digests)
	marker := false
	for _, d := range smp.Digests {
		assert.False(t, internal(d.Schema, d.Text), d.Text)
		marker = marker || strings.Contains(d.Text, "atc_evidence_marker")
	}
	assert.True(t, marker, "the application statement is kept")

	raw, err := conn.Query(t.Context(), queries["digests"])
	require.NoError(t, err)
	for _, r := range raw {
		assert.False(t, internal(r["db"], r["text"]), "the SQL filter already drops %q", r["text"])
	}
}

// TestRealMySQLIdleBlocker holds a row lock in an open transaction that then goes idle, makes another session wait
// for it, and checks the sampler names the blocker's UPDATE and its transaction's age.
func TestRealMySQLIdleBlocker(t *testing.T) {
	dial := realDialer(t)
	blocker, db := testDB(t, dial)
	rows, err := blocker.Query(t.Context(), queries["thread_id"])
	require.NoError(t, err)
	require.Len(t, rows, 1)
	thread := atoi(rows[0]["id"])
	for _, q := range []string{"BEGIN", "UPDATE " + db + ".t SET v = 1 WHERE id = 1", "SELECT COUNT(*) FROM " + db + ".t"} {
		_, err = blocker.Query(t.Context(), q)
		require.NoError(t, err, q)
	}
	t.Cleanup(func() { _, _ = blocker.Query(context.Background(), "ROLLBACK") })

	cfg, err := mysql.ParseDSN(os.Getenv("ATC_TEST_MYSQL_DSN"))
	require.NoError(t, err)
	cfg.Timeout, cfg.ReadTimeout, cfg.WriteTimeout = 2*time.Second, 15*time.Second, time.Second
	waiter, err := MySQLDialer(cfg)(t.Context())
	require.NoError(t, err)
	t.Cleanup(func() { _ = waiter.Close() })
	_, err = waiter.Query(t.Context(), "SET SESSION innodb_lock_wait_timeout = 8")
	require.NoError(t, err)
	done := make(chan error, 1)
	go func() {
		_, err := waiter.Query(context.Background(), "UPDATE "+db+".t SET v = 2 WHERE id = 1")
		done <- err
	}()

	start := time.Now()
	s := New(dial, func() float64 { return time.Since(start).Seconds() }, "/proc")
	t.Cleanup(s.Close)
	var got *Blocker
	for i := 0; got == nil && i < 6; i++ {
		time.Sleep(time.Second)
		smp, ok := s.Sample(t.Context(), time.Since(start).Seconds())
		require.True(t, ok)
		for _, b := range Of(smp).Blockers {
			if b.ThreadID == thread {
				got = &b
			}
		}
	}
	require.NotNil(t, got, "the idle blocker is read while the other session waits")
	assert.Regexp(t, `^[0-9a-f]{32,64}$`, got.Digest)
	assert.Contains(t, got.DigestText, "UPDATE")
	assert.Contains(t, got.DigestText, "`t`")
	require.NotNil(t, got.TrxAgeS)
	assert.GreaterOrEqual(t, *got.TrxAgeS, int64(0))
	_, _ = blocker.Query(t.Context(), "ROLLBACK")
	require.NoError(t, <-done)
}
