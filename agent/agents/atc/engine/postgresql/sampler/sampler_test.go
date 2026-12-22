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
	"database/sql/driver"
	"errors"
	"path/filepath"
	"strings"
	"testing"

	"github.com/lib/pq"
	"github.com/lib/pq/pqerror"
	"github.com/sirupsen/logrus"
	logtest "github.com/sirupsen/logrus/hooks/test"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/sample"
)

type fakeClock struct{ t float64 }

func (c *fakeClock) now() float64 { return c.t }

// fakeDB answers by the view a query reads; rows use the column aliases the sampler selects.
type fakeDB struct {
	clock            *fakeClock
	queries          []string
	latency          float64
	fail             []error
	activity, stats  Row
	settings         Row
	connects, open   int
	conn             *fakeConn
	settingsFailures int
	waits            []Row
	statements       []Row
	statementsErr    error
	replication      Row
	replicationErr   error
	replicationEmpty bool
}

func newFakeDB(c *fakeClock) *fakeDB {
	return &fakeDB{
		clock: c,
		activity: Row{
			"active": int64(2), "total": int64(10), "lock_waiters": int64(0), "idle_in_xact": int64(0), "oldest_xact_age_s": nil,
			"client_backends": int64(12),
		},
		stats: Row{
			"xact": []byte("100"), "blks_read": []byte("5"), "tup_returned": []byte("1000"),
			"temp_files": []byte("0"), "deadlocks_conflicts": []byte("0"),
		},
		settings:    Row{"max_connections": int64(100), "reserved": int64(3), "server_version_num": int64(170012)},
		replication: Row{"in_recovery": false, "receiver_status": nil, "lag_s": nil},
	}
}

func (db *fakeDB) dial(context.Context) (Conn, error) {
	db.connects++
	db.open++
	db.conn = &fakeConn{db: db}
	return db.conn, nil
}

func (db *fakeDB) answer(q string) ([]Row, error) {
	switch {
	case strings.Contains(q, "pg_blocking_pids"):
		return db.waits, nil
	case strings.Contains(q, "pg_stat_statements"):
		if db.statementsErr != nil {
			return nil, db.statementsErr
		}
		return db.statements, nil
	case strings.Contains(q, "pg_is_in_recovery"):
		if db.replicationErr != nil {
			return nil, db.replicationErr
		}
		if db.replicationEmpty {
			return nil, nil
		}
		return []Row{db.replication}, nil
	case strings.Contains(q, "pg_stat_activity"):
		return []Row{db.activity}, nil
	case strings.Contains(q, "pg_stat_database"):
		return []Row{db.stats}, nil
	case strings.Contains(q, "current_setting"):
		if db.settingsFailures > 0 {
			db.settingsFailures--
			return nil, &pq.Error{Code: "57014", Message: "canceling statement due to statement timeout"}
		}
		return []Row{db.settings}, nil
	}
	panic("unexpected query " + q)
}

type fakeConn struct {
	db     *fakeDB
	closed bool
}

func (c *fakeConn) Query(_ context.Context, q string, _ ...any) ([]Row, error) {
	db := c.db
	db.queries = append(db.queries, q)
	db.clock.t += db.latency
	if len(db.fail) > 0 {
		err := db.fail[0]
		db.fail = db.fail[1:]
		return nil, err
	}
	return db.answer(q)
}

func (c *fakeConn) Close() error {
	if !c.closed {
		c.closed = true
		c.db.open--
	}
	return nil
}

type env struct {
	clock *fakeClock
	db    *fakeDB
	s     *Sampler
	hook  *logtest.Hook
}

func setup(t *testing.T) env {
	t.Helper()
	c := &fakeClock{}
	db := newFakeDB(c)
	l, hook := logtest.NewNullLogger()
	return env{clock: c, db: db, hook: hook, s: New(db.dial, c.now, filepath.Join(t.TempDir(), "no-proc"), logrus.NewEntry(l))}
}

type view struct {
	sample.Sample
	*Readings
}

func (e env) run(t *testing.T, seconds, start int) []*view {
	t.Helper()
	var out []*view
	for i := start; i < start+seconds; i++ {
		e.clock.t = float64(i)
		out = append(out, e.tick(t, float64(i)))
	}
	return out
}

func (e env) tick(t *testing.T, now float64) *view {
	t.Helper()
	s, ok := e.s.Sample(t.Context(), now)
	if !ok {
		return nil
	}
	return &view{Sample: s, Readings: Of(s)}
}

func count(qs []string, part string) int {
	c := 0
	for _, q := range qs {
		if strings.Contains(q, part) {
			c++
		}
	}
	return c
}

func TestFastSampleReadsActivityAndRates(t *testing.T) {
	e := setup(t)
	e.db.activity["lock_waiters"] = int64(3)
	e.db.activity["oldest_xact_age_s"] = 12.5
	first := e.run(t, 1, 0)[0]
	require.NotNil(t, first)
	require.NotNil(t, first.Readings)
	assert.Nil(t, first.Rates["xact"])
	e.db.stats["xact"] = []byte("160")
	second := e.run(t, 1, 1)[0]
	require.NotNil(t, second)
	require.NotNil(t, second.Rates["xact"])
	assert.InDelta(t, 60.0, *second.Rates["xact"], 1e-9)
	require.NotNil(t, second.Activity)
	assert.Equal(t, 3, second.Activity.LockWaiters)
	assert.Equal(t, 2, second.Activity.Active)
	assert.Equal(t, 10, second.Activity.Total)
	require.NotNil(t, second.Activity.OldestXactAgeS)
	assert.InDelta(t, 12.5, *second.Activity.OldestXactAgeS, 1e-9)
	assert.Empty(t, second.Errors)
	for _, k := range Counters {
		assert.Contains(t, second.Rates, k)
	}
}

func TestFastSampleIsTwoQueries(t *testing.T) {
	e := setup(t)
	e.run(t, 1, 0)
	before := len(e.db.queries)
	e.run(t, 1, 1)
	assert.Equal(t, 2, len(e.db.queries)-before)
}

func TestNullOldestTransactionIsNil(t *testing.T) {
	e := setup(t)
	s := e.run(t, 1, 0)[0]
	require.NotNil(t, s.Activity)
	assert.Nil(t, s.Activity.OldestXactAgeS)
}

func TestCounterResetGivesNilRate(t *testing.T) {
	e := setup(t)
	e.db.stats["xact"] = []byte("160")
	e.run(t, 1, 0)
	e.db.stats["xact"] = []byte("10")
	s := e.run(t, 1, 1)[0]
	require.NotNil(t, s)
	assert.Contains(t, s.Rates, "xact")
	assert.Nil(t, s.Rates["xact"])
	assert.Empty(t, s.Errors)
	e.db.stats["xact"] = []byte("30")
	s = e.run(t, 1, 2)[0]
	require.NotNil(t, s.Rates["xact"])
	assert.InDelta(t, 20.0, *s.Rates["xact"], 1e-9)
}

func TestNumericColumnsOfEveryDriverType(t *testing.T) {
	for _, v := range []any{int64(7), 7.0, []byte("7"), "7", int32(7)} {
		got, ok := num(v)
		assert.True(t, ok, "%T", v)
		assert.InDelta(t, 7.0, got, 1e-9, "%T", v)
	}
	_, ok := num(nil)
	assert.False(t, ok)
	_, ok = num([]byte("x"))
	assert.False(t, ok)
}

func TestFreeConnections(t *testing.T) {
	e := setup(t)
	assert.Equal(t, -1, e.s.FreeConnections(t.Context()))
	e.db.activity["total"] = int64(40)
	e.db.activity["client_backends"] = int64(44)
	s := e.run(t, 1, 0)[0]
	assert.Equal(t, 53, e.s.FreeConnections(t.Context()))
	require.NotNil(t, s.FreeConnections)
	assert.Equal(t, 53, *s.FreeConnections)
	assert.Equal(t, 40, s.Activity.Total)
	assert.Equal(t, 44, s.Activity.ClientBackends)
	assert.Equal(t, 100, s.MaxConnections)
	require.NotNil(t, s.Settings)
	assert.Equal(t, Settings{MaxConnections: 100, Reserved: 3, Version: 170012}, *s.Settings)
}

func TestFreeConnectionsUnknownBeforeSettings(t *testing.T) {
	e := setup(t)
	e.db.settingsFailures = 1
	s := e.run(t, 1, 0)[0]
	require.NotNil(t, s)
	assert.Nil(t, s.Settings)
	assert.Nil(t, s.FreeConnections)
	assert.Equal(t, -1, e.s.FreeConnections(t.Context()))
}

func TestSettingsEverySixtySeconds(t *testing.T) {
	e := setup(t)
	for _, s := range e.run(t, 61, 0) {
		require.NotNil(t, s.Settings)
	}
	assert.Equal(t, 2, count(e.db.queries, "current_setting"))
}

func TestBackoffAfterThreeSlowSamples(t *testing.T) {
	e := setup(t)
	e.db.latency = 0.13
	e.run(t, 3, 0)
	assert.Equal(t, ModeSlow, e.s.Mode())
	assert.Equal(t, "late samples", e.s.SlowReason())
	e.db.latency = 0
	e.clock.t = 299
	assert.Equal(t, ModeSlow, e.tick(t, 299).Mode)
	e.clock.t = 303
	assert.Equal(t, ModeNormal, e.tick(t, 303).Mode)
}

func TestTwoSlowSamplesAreNotEnough(t *testing.T) {
	e := setup(t)
	e.db.latency = 0.13
	e.run(t, 2, 0)
	e.db.latency = 0
	e.run(t, 2, 2)
	assert.Equal(t, ModeNormal, e.s.Mode())
}

func TestBackoffOnOwnTime(t *testing.T) {
	e := setup(t)
	e.db.latency = 0.01
	modes := make([]string, 0, 80)
	for i := range 80 {
		e.clock.t = float64(i)
		e.tick(t, float64(i))
		modes = append(modes, e.s.Mode())
	}
	assert.Equal(t, ModeNormal, modes[0])
	assert.Equal(t, ModeSlow, modes[len(modes)-1])
	assert.Equal(t, "own database time", e.s.SlowReason())
	assert.Positive(t, e.s.OwnDBSeconds())
}

func TestCheapSamplerStaysNormal(t *testing.T) {
	e := setup(t)
	e.db.latency = 0.002
	e.run(t, 130, 0)
	assert.Equal(t, ModeNormal, e.s.Mode())
	assert.InDelta(t, 0.002*float64(len(e.db.queries)), e.s.OwnDBSeconds(), 1e-9)
}

func TestSlowModeSamplesEveryTenSeconds(t *testing.T) {
	e := setup(t)
	e.db.latency = 0.13
	e.run(t, 3, 0)
	e.db.latency = 0
	var got []int
	for i, s := range e.run(t, 300, 3) {
		if s != nil {
			got = append(got, i+3)
		}
	}
	require.NotEmpty(t, got)
	for i := 1; i < len(got); i++ {
		assert.Equal(t, 10, got[i]-got[i-1])
	}
	assert.Less(t, got[len(got)-1], 303)
	assert.GreaterOrEqual(t, got[len(got)-1], 290)
}

func TestLostConnectionRedials(t *testing.T) {
	for name, err := range map[string]error{
		"class 08":    &pq.Error{Code: "08006", Message: "connection failure"},
		"bad conn":    driver.ErrBadConn,
		"wrapped 08":  errors.Join(errors.New("query"), &pq.Error{Code: "08003"}),
		"fatal error": &pq.Error{Severity: "FATAL", Code: "57P01", Message: "terminating connection"},
	} {
		t.Run(name, func(t *testing.T) {
			e := setup(t)
			e.run(t, 1, 0)
			first := e.db.conn
			e.db.fail = []error{err}
			s := e.run(t, 1, 1)[0]
			require.NotNil(t, s)
			assert.NotEmpty(t, s.Errors)
			assert.True(t, first.closed)
			s = e.run(t, 1, 2)[0]
			require.NotNil(t, s)
			assert.Equal(t, 2, e.db.connects)
			assert.Equal(t, 1, e.db.open)
			assert.NotSame(t, first, e.db.conn)
			for _, v := range s.Rates {
				assert.Nil(t, v)
			}
		})
	}
}

func TestQueryErrorKeepsConnection(t *testing.T) {
	e := setup(t)
	e.run(t, 1, 0)
	conn := e.db.conn
	e.db.fail = []error{&pq.Error{Code: "57014", Message: "canceling statement due to statement timeout"}}
	s := e.run(t, 1, 1)[0]
	require.NotNil(t, s)
	assert.Len(t, s.Errors, 1)
	assert.Nil(t, s.Activity)
	assert.NotNil(t, s.Rates)
	assert.Same(t, conn, e.db.conn)
	assert.False(t, conn.closed)
}

func TestFreeConnectionsUnknownWhileDisconnected(t *testing.T) {
	e := setup(t)
	e.run(t, 1, 0)
	e.db.fail = []error{driver.ErrBadConn}
	e.run(t, 1, 1)
	assert.Equal(t, -1, e.s.FreeConnections(t.Context()))
}

func TestCloseClosesTheConnection(t *testing.T) {
	e := setup(t)
	e.run(t, 1, 0)
	e.s.Close()
	assert.True(t, e.db.conn.closed)
	assert.Equal(t, 0, e.db.open)
}

func TestStatementTextNeverRead(t *testing.T) {
	all := make([]string, 0, 2+len(queries))
	all = append(all, locksQuery(13), locksQuery(17))
	for _, q := range queries {
		all = append(all, q)
	}
	for _, q := range all {
		assert.NotRegexp(t, `\.query\b`, q)
		assert.NotRegexp(t, `\bquery\b`, q)
	}
	assert.Contains(t, statementsQuery, "FROM pg_stat_statements")
	assert.NotContains(t, statementsQuery, "pg_stat_activity")
}

func TestLocksQueryOnlyWithWaiters(t *testing.T) {
	e := setup(t)
	e.db.waits = []Row{{
		"waiting_pid": int64(101), "blocking_pid": int64(202), "waiting_query_id": int64(-7), "blocking_query_id": nil,
		"blocking_state": "idle in transaction", "wait_s": []byte("3.5"), "blocking_xact_age_s": 12.0,
	}}
	s := e.run(t, 3, 0)
	assert.Zero(t, count(e.db.queries, "pg_blocking_pids"))
	assert.Nil(t, s[2].Waits)
	e.db.activity["lock_waiters"] = int64(2)
	s = e.run(t, 1, 3)
	require.Equal(t, 1, count(e.db.queries, "pg_blocking_pids"))
	for _, q := range e.db.queries {
		if strings.Contains(q, "pg_blocking_pids") {
			assert.Contains(t, q, "LIMIT 100")
		}
	}
	require.Len(t, s[0].Waits, 1)
	w := s[0].Waits[0]
	assert.Equal(t, int32(101), w.WaitingPID)
	assert.Equal(t, int32(202), w.BlockingPID)
	assert.Equal(t, "-7", w.WaitingQueryID)
	assert.Empty(t, w.BlockingQueryID)
	assert.Equal(t, "idle in transaction", w.BlockingState)
	require.NotNil(t, w.WaitS)
	assert.InDelta(t, 3.5, *w.WaitS, 1e-9)
	require.NotNil(t, w.BlockingXactAgeS)
	assert.InDelta(t, 12.0, *w.BlockingXactAgeS, 1e-9)
}

func TestLocksQuerySkippedBeforeVersionIsKnown(t *testing.T) {
	e := setup(t)
	e.db.settingsFailures = 1
	e.db.activity["lock_waiters"] = int64(2)
	e.run(t, 1, 0)
	assert.Zero(t, count(e.db.queries, "pg_blocking_pids"))
}

func TestLocksQueryVersion(t *testing.T) {
	assert.NotContains(t, locksQuery(13), "query_id")
	assert.Contains(t, locksQuery(14), "query_id")
	assert.Contains(t, locksQuery(17), "query_id")
	assert.Contains(t, locksQuery(13), "LIMIT 100")
}

func statementRow(id int64, calls int64, ms float64, rows int64) Row {
	return Row{"queryid": id, "query": "SELECT $1", "calls": calls, "total_exec_time": ms, "rows": rows}
}

func TestStatementDeltasAndMean(t *testing.T) {
	e := setup(t)
	e.db.statements = []Row{statementRow(42, 10, 50, 100)}
	first := e.run(t, 1, 0)[0]
	require.Len(t, first.Statements, 1)
	assert.Equal(t, "42", first.Statements[0].QueryID)
	assert.Equal(t, "SELECT $1", first.Statements[0].Text)
	assert.Nil(t, first.Statements[0].CallsDelta)
	assert.Nil(t, first.Statements[0].SecondsDelta)
	assert.Nil(t, first.MeanMs)
	between := e.run(t, 4, 1)
	for _, s := range between {
		assert.Nil(t, s.Statements)
	}
	e.db.statements = []Row{statementRow(42, 30, 250, 160), statementRow(43, 5, 10, 5)}
	s := e.run(t, 1, 5)[0]
	require.Len(t, s.Statements, 2)
	st := s.Statements[0]
	require.NotNil(t, st.CallsDelta)
	assert.Equal(t, int64(20), *st.CallsDelta)
	require.NotNil(t, st.SecondsDelta)
	assert.InDelta(t, 0.2, *st.SecondsDelta, 1e-9)
	require.NotNil(t, st.RowsDelta)
	assert.Equal(t, int64(60), *st.RowsDelta)
	assert.Nil(t, s.Statements[1].CallsDelta)
	require.NotNil(t, s.MeanMs)
	assert.InDelta(t, 10.0, *s.MeanMs, 1e-9)
	assert.Equal(t, 2, count(e.db.queries, "pg_stat_statements"))
}

func TestStatementCountersBackwardsGiveNilDeltas(t *testing.T) {
	e := setup(t)
	e.db.statements = []Row{statementRow(42, 10, 50, 100)}
	e.run(t, 5, 0)
	e.db.statements = []Row{statementRow(42, 3, 5, 1)}
	s := e.run(t, 1, 5)[0]
	require.Len(t, s.Statements, 1)
	assert.Nil(t, s.Statements[0].CallsDelta)
	assert.Nil(t, s.Statements[0].SecondsDelta)
	assert.Nil(t, s.Statements[0].RowsDelta)
	assert.Nil(t, s.MeanMs)
}

func TestLargeQueryIDIsExact(t *testing.T) {
	assert.Equal(t, "-8817232417238476153", id(int64(-8817232417238476153)))
	assert.Equal(t, "9007199254740993", id([]byte("9007199254740993")))
	assert.Empty(t, id(nil))
}

func TestStatementWithoutQueryIDIsSkipped(t *testing.T) {
	e := setup(t)
	e.db.statements = []Row{{"queryid": nil, "query": "<insufficient privilege>"}, statementRow(42, 10, 50, 100)}
	s := e.run(t, 1, 0)[0]
	require.Len(t, s.Statements, 1)
	assert.Equal(t, "42", s.Statements[0].QueryID)
}

func TestStatementsExcludeOwnUser(t *testing.T) {
	assert.Contains(t, statementsQuery, "userid <> (SELECT oid FROM pg_roles WHERE rolname = current_user)")
	assert.Contains(t, statementsQuery, "GROUP BY queryid ORDER BY total_exec_time DESC LIMIT 50")
}

func TestStatementsMissingDisablesGroup(t *testing.T) {
	for _, code := range []string{"42P01", "55000"} {
		t.Run(code, func(t *testing.T) {
			e := setup(t)
			e.db.statementsErr = &pq.Error{Code: pqerror.Code(code), Message: "pg_stat_statements is missing"}
			logged := 0
			for _, s := range e.run(t, 9*60+1, 0) {
				require.NotNil(t, s)
				for _, msg := range s.Errors {
					if strings.HasPrefix(msg, "statements: ") {
						logged++
					}
				}
			}
			assert.Equal(t, 1, count(e.db.queries, "pg_stat_statements"))
			assert.Equal(t, 1, logged)
			assert.Equal(t, 1, e.db.connects)
			e.db.statementsErr = nil
			e.run(t, 60, 9*60+1)
			assert.Equal(t, 2, count(e.db.queries, "pg_stat_statements"))
		})
	}
}

func TestStatementsOtherErrorIsNotDisabling(t *testing.T) {
	e := setup(t)
	e.db.statementsErr = &pq.Error{Code: "57014", Message: "canceling statement due to statement timeout"}
	e.run(t, 11, 0)
	assert.Equal(t, 3, count(e.db.queries, "pg_stat_statements"))
}

func TestReplicationOnPrimaryIsNil(t *testing.T) {
	e := setup(t)
	s := e.run(t, 1, 0)[0]
	assert.Empty(t, s.Errors)
	assert.Nil(t, s.Replication)
	assert.Equal(t, 1, count(e.db.queries, "pg_is_in_recovery"))
}

func TestReplicationLag(t *testing.T) {
	e := setup(t)
	e.db.replication = Row{"in_recovery": true, "receiver_status": "streaming", "lag_s": []byte("75")}
	s := e.run(t, 1, 0)[0]
	require.NotNil(t, s.Replication)
	assert.True(t, s.Replication.InRecovery)
	assert.True(t, s.Replication.Streaming)
	require.NotNil(t, s.Replication.LagS)
	assert.InDelta(t, 75.0, *s.Replication.LagS, 1e-9)
	e.db.replication = Row{"in_recovery": true, "receiver_status": nil, "lag_s": nil}
	s = e.run(t, 5, 1)[4]
	require.NotNil(t, s.Replication)
	assert.Equal(t, Replication{InRecovery: true}, *s.Replication)
}

func standbyRow() Row {
	return Row{
		"in_recovery": true, "receiver_status": "streaming", "lag_s": []byte("75"),
		"apply_delay_s": []byte("0"), "receiver_expected": true,
	}
}

func TestReplicationCarriedBetweenReads(t *testing.T) {
	e := setup(t)
	e.db.replication = standbyRow()
	lag := 75.0
	for i, s := range e.run(t, 10, 0) {
		require.NotNil(t, s, "t=%d", i)
		assert.Equal(t, &Replication{InRecovery: true, Streaming: true, ReceiverExpected: true, LagS: &lag}, s.Replication, "t=%d", i)
	}
	assert.Equal(t, 2, count(e.db.queries, "pg_is_in_recovery"))
}

func TestReplicationCarryIsACopy(t *testing.T) {
	e := setup(t)
	e.db.replication = standbyRow()
	got := e.run(t, 2, 0)
	got[1].Replication.InRecovery = false
	*got[1].Replication.LagS = 1
	assert.True(t, e.s.replication.InRecovery)
	assert.InDelta(t, 75.0, *e.s.replication.LagS, 1e-9)
}

func TestReplicationCarryEndsOnFailedRead(t *testing.T) {
	e := setup(t)
	e.db.replication = standbyRow()
	got := e.run(t, 5, 0)
	require.NotNil(t, got[4].Replication)
	e.db.replicationErr = &pq.Error{Code: "57014", Message: "canceling statement due to statement timeout"}
	for i, s := range e.run(t, 5, 5) {
		assert.Nil(t, s.Replication, "t=%d", i+5)
	}
}

func TestReplicationCarryEndsWhenNoRows(t *testing.T) {
	e := setup(t)
	e.db.replication = standbyRow()
	e.run(t, 5, 0)
	e.db.replicationEmpty = true
	for i, s := range e.run(t, 5, 5) {
		assert.Nil(t, s.Replication, "t=%d", i+5)
	}
}

func TestReplicationCarryExpiresWhenOld(t *testing.T) {
	e := setup(t)
	e.db.replication = standbyRow()
	require.NotNil(t, e.run(t, 1, 0)[0].Replication)
	e.s.replicationAt = -10.5
	assert.Nil(t, e.run(t, 1, 1)[0].Replication)
	e.s.replicationAt = -8.0
	assert.NotNil(t, e.run(t, 1, 2)[0].Replication)
}

func TestReplicationPrimaryStaysNil(t *testing.T) {
	e := setup(t)
	for i, s := range e.run(t, 10, 0) {
		assert.Nil(t, s.Replication, "t=%d", i)
	}
}

func TestReplicationReadsDelayAndReceiver(t *testing.T) {
	e := setup(t)
	e.db.replication = Row{
		"in_recovery": true, "receiver_status": nil, "lag_s": []byte("400"),
		"apply_delay_s": []byte("300"), "receiver_expected": true,
	}
	r := e.run(t, 1, 0)[0].Replication
	require.NotNil(t, r)
	assert.InDelta(t, 300.0, r.ApplyDelayS, 1e-9)
	assert.True(t, r.ReceiverExpected)

	e = setup(t)
	e.db.replication = Row{
		"in_recovery": true, "receiver_status": nil, "lag_s": nil, "apply_delay_s": nil, "receiver_expected": nil,
	}
	r = e.run(t, 1, 0)[0].Replication
	require.NotNil(t, r)
	assert.Zero(t, r.ApplyDelayS)
	assert.False(t, r.ReceiverExpected)

	e = setup(t)
	e.db.replication = Row{"in_recovery": true, "receiver_status": nil, "lag_s": nil}
	r = e.run(t, 1, 0)[0].Replication
	require.NotNil(t, r)
	assert.Zero(t, r.ApplyDelayS)
	assert.False(t, r.ReceiverExpected)
}

func TestReplicationQueryNeverSelectsConninfo(t *testing.T) {
	q := queries["replication"]
	assert.Contains(t, q, "receiver_expected")
	assert.Contains(t, q, "apply_delay_s")
	assert.NotContains(t, q, "AS primary_conninfo")
}

func TestSettingsQuerySubtractsReservedConnections(t *testing.T) {
	assert.Contains(t, queries["settings"], "superuser_reserved_connections")
	assert.Contains(t, queries["settings"], "reserved_connections")
	assert.Contains(t, queries["settings"], "coalesce")
}

func warnings(e env) []string {
	var out []string
	for _, en := range e.hook.AllEntries() {
		if en.Level == logrus.WarnLevel {
			out = append(out, en.Message)
		}
	}
	return out
}

func TestStatementsFailureLoggedOnce(t *testing.T) {
	e := setup(t)
	e.db.statementsErr = &pq.Error{Code: "57014", Message: "canceling statement due to statement timeout"}
	e.run(t, 21, 0)
	require.GreaterOrEqual(t, count(e.db.queries, "pg_stat_statements"), 2)
	got := warnings(e)
	require.Len(t, got, 1)
	assert.Contains(t, got[0], "pg_stat_statements")
	assert.Contains(t, got[0], "statement timeout")

	e.db.statementsErr = nil
	e.run(t, 10, 21)
	assert.Len(t, warnings(e), 1, "a success logs nothing")
	e.db.statementsErr = &pq.Error{Code: "42P01", Message: "relation does not exist"}
	e.run(t, 10, 31)
	assert.Len(t, warnings(e), 2, "a new failure after a success logs again")
}
