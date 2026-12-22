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

import (
	"context"
	"database/sql"
	"net/url"
	"os"
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/dsn"
)

func realDialer(t *testing.T) Dialer {
	t.Helper()
	return dialerFor(t, "ATC_TEST_PG_DSN")
}

func dialerFor(t *testing.T, env string) Dialer {
	t.Helper()
	if testing.Short() {
		t.Skip("real PostgreSQL test skipped in short mode")
	}
	raw := os.Getenv(env)
	if raw == "" {
		t.Skip(env + " is not set")
	}
	c, err := dsn.Parse(raw)
	require.NoError(t, err)
	return PostgresDialer(c)
}

// sampleFor samples s once per second for n seconds of a real clock.
func sampleFor(t *testing.T, s *Sampler, clock func() float64, n int, each func(i int, v view) bool) {
	t.Helper()
	for i := range n {
		for clock() < float64(i) {
			time.Sleep(10 * time.Millisecond)
		}
		smp, ok := s.Sample(t.Context(), clock())
		require.True(t, ok, "sample %d", i)
		if each(i, view{Sample: smp, Readings: Of(smp)}) {
			return
		}
	}
}

// loadSession opens one session as the test container's superuser, which build.sh gives the pmm user's password.
func loadSession(t *testing.T) *sql.Conn {
	t.Helper()
	u, err := url.Parse(os.Getenv("ATC_TEST_PG_DSN"))
	require.NoError(t, err)
	pass, _ := u.User.Password()
	u.User = url.UserPassword("postgres", pass)
	db, err := sql.Open("postgres", u.String())
	require.NoError(t, err)
	t.Cleanup(func() { _ = db.Close() })
	conn, err := db.Conn(t.Context())
	require.NoError(t, err)
	t.Cleanup(func() { _ = conn.Close() })
	return conn
}

func backendPID(t *testing.T, c *sql.Conn) int32 {
	t.Helper()
	var pid int32
	require.NoError(t, c.QueryRowContext(t.Context(), "SELECT pg_backend_pid()").Scan(&pid))
	return pid
}

// statementsLater returns the statements of the next statements read, which follows the sampler's own queries.
func statementsLater(t *testing.T, s *Sampler, clock func() float64) []Statement {
	t.Helper()
	for clock() < 5 {
		time.Sleep(10 * time.Millisecond)
	}
	smp, ok := s.Sample(t.Context(), clock())
	require.True(t, ok)
	r := Of(smp)
	require.NotNil(t, r)
	require.NotEmpty(t, r.Statements)
	return r.Statements
}

func TestRealServerLockWait(t *testing.T) {
	dial := realDialer(t)
	holder, waiter := loadSession(t), loadSession(t)
	ctx := t.Context()
	_, err := holder.ExecContext(ctx, "CREATE TABLE IF NOT EXISTS atc_lock_test (id int PRIMARY KEY)")
	require.NoError(t, err)
	_, err = holder.ExecContext(ctx, "INSERT INTO atc_lock_test VALUES (1) ON CONFLICT DO NOTHING")
	require.NoError(t, err)
	holderPID, waiterPID := backendPID(t, holder), backendPID(t, waiter)

	tx, err := holder.BeginTx(ctx, nil)
	require.NoError(t, err)
	t.Cleanup(func() { _ = tx.Rollback() })
	_, err = tx.ExecContext(ctx, "SELECT id FROM atc_lock_test WHERE id = 1 FOR UPDATE")
	require.NoError(t, err)
	waitCtx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() {
		_, err := waiter.ExecContext(waitCtx, "SELECT id FROM atc_lock_test WHERE id = 1 FOR UPDATE")
		done <- err
	}()
	time.Sleep(300 * time.Millisecond)

	start := time.Now()
	clock := func() float64 { return time.Since(start).Seconds() }
	s := New(dial, clock, "/proc", nil)
	t.Cleanup(s.Close)
	var found *Wait
	sampleFor(t, s, clock, 3, func(i int, v view) bool {
		assert.Empty(t, v.Errors, "sample %d", i)
		require.NotNil(t, v.Readings, "sample %d", i)
		for _, w := range v.Waits {
			if w.WaitingPID == waiterPID && w.BlockingPID == holderPID {
				found = &w
				return true
			}
		}
		return false
	})
	require.NotNil(t, found, "no wait of %d on %d", waiterPID, holderPID)
	assert.Equal(t, "idle in transaction", found.BlockingState)
	assert.NotEmpty(t, found.WaitingQueryID)
	require.NotNil(t, found.WaitS)
	require.NotNil(t, found.BlockingXactAgeS)
	assert.Positive(t, *found.BlockingXactAgeS)

	require.NoError(t, tx.Rollback())
	require.NoError(t, <-done)
}

func TestRealServerStandby(t *testing.T) {
	dial := dialerFor(t, "ATC_TEST_PG_REPLICA_DSN")
	start := time.Now()
	clock := func() float64 { return time.Since(start).Seconds() }
	s := New(dial, clock, "/proc", nil)
	t.Cleanup(s.Close)
	var replications []*Replication
	sampleFor(t, s, clock, 10, func(i int, v view) bool {
		assert.Empty(t, v.Errors, "sample %d", i)
		require.NotNil(t, v.Readings, "sample %d", i)
		if v.Replication != nil {
			replications = append(replications, v.Replication)
		}
		return false
	})
	require.NotEmpty(t, replications)
	for _, r := range replications {
		assert.True(t, r.InRecovery)
		assert.True(t, r.Streaming)
		assert.True(t, r.ReceiverExpected)
		assert.Zero(t, r.ApplyDelayS)
		require.NotNil(t, r.LagS)
	}
}

func TestRealServerSample(t *testing.T) {
	dial := realDialer(t)
	start := time.Now()
	clock := func() float64 { return time.Since(start).Seconds() }
	s := New(dial, clock, "/proc", nil)
	t.Cleanup(s.Close)

	got := make([]view, 0, 3)
	for i := range 3 {
		for clock() < float64(i) {
			time.Sleep(10 * time.Millisecond)
		}
		smp, ok := s.Sample(t.Context(), clock())
		require.True(t, ok, "sample %d", i)
		got = append(got, view{Sample: smp, Readings: Of(smp)})
	}
	for i, v := range got {
		assert.Empty(t, v.Errors, "sample %d", i)
		require.NotNil(t, v.Readings, "sample %d", i)
		assert.NotNil(t, v.Activity, "sample %d", i)
		assert.NotNil(t, v.Settings, "sample %d", i)
	}
	assert.NotNil(t, got[1].Rates["xact"])
	free := s.FreeConnections(t.Context())
	assert.Positive(t, free)
	set := got[2].Settings
	require.NotNil(t, set)
	assert.LessOrEqual(t, free, set.MaxConnections-set.Reserved-1, "the sampler's own session takes a slot")
	assert.GreaterOrEqual(t, got[2].Activity.ClientBackends, got[2].Activity.Total+1)
	assert.Positive(t, got[0].MaxConnections)
	assert.Positive(t, s.OwnDBSeconds())
	assert.Nil(t, got[0].Replication)
	assert.NotNil(t, got[0].Statements)
	for _, st := range append(got[0].Statements, statementsLater(t, s, clock)...) {
		for _, own := range []string{"AS client_backends", "AS deadlocks_conflicts", "rolname = current_user"} {
			assert.NotContains(t, st.Text, own, "the sampler's own statement %s is not excluded", st.QueryID)
		}
	}
	require.NotNil(t, got[2].Settings)
	assert.GreaterOrEqual(t, got[2].Settings.Version, 130000)

	rows, err := s.conn.Query(t.Context(), "SHOW transaction_read_only")
	require.NoError(t, err)
	require.Len(t, rows, 1)
	assert.Equal(t, "on", rows[0]["transaction_read_only"])
}
