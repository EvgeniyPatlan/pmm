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
	"os"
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
