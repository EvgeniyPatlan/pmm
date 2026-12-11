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
			got = append(got, smp)
		}
	}
	require.GreaterOrEqual(t, len(got), 29)
	okCount, p99Set := 0, false
	for _, smp := range got {
		if smp.Status != nil && len(smp.Errors) == 0 {
			okCount++
		}
		p99Set = p99Set || smp.P99 != nil
		assert.Contains(t, []string{ModeNormal, ModeSlow}, smp.Mode)
	}
	assert.GreaterOrEqual(t, okCount, 29, "samples without errors")
	assert.True(t, p99Set, "p99 is set after 5 s")
	assert.Positive(t, s.OwnDBSeconds())
	assert.Positive(t, got[0].MaxConnections)
	var host *Host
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
	smp, ok := s.Sample(t.Context(), 0)
	require.True(t, ok)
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
