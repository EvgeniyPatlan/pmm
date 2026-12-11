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
	"database/sql"
	"database/sql/driver"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"github.com/go-sql-driver/mysql"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

const ps = 1_000_000_000_000

type fakeClock struct{ t float64 }

func (c *fakeClock) now() float64 { return c.t }

type failure struct {
	part string
	err  error
}

// fakeDB answers by table name, like the spike's FakeDB; rows use the column aliases the sampler selects.
type fakeDB struct {
	clock                           *fakeClock
	queries                         []string
	latency                         float64
	fail                            []failure
	status                          map[string]float64
	limit, maxConnections, inUse    int
	ownPS, userPS                   int64
	locks, replica, sessions, dgsts []Row
	history, trxAge                 []Row
	hist                            [][2]int64
	connects, open, maxOpen         int
	threadID                        int
	connectFailures                 int
	conn                            *fakeConn
}

func newFakeDB(c *fakeClock) *fakeDB {
	return &fakeDB{
		clock: c,
		status: map[string]float64{
			"Threads_running": 2, "Threads_connected": 5, "Innodb_row_lock_current_waits": 0,
			"Questions": 1000, "Innodb_row_lock_waits": 0, "Innodb_row_lock_time": 0,
		},
		limit: 10, maxConnections: 151, inUse: 1, threadID: 100,
	}
}

func (db *fakeDB) dial(context.Context) (Conn, error) {
	db.connects++
	if db.connectFailures > 0 {
		db.connectFailures--
		return nil, &mysql.MySQLError{Number: 2003, Message: "Can't connect"}
	}
	db.open++
	db.maxOpen = max(db.maxOpen, db.open)
	db.threadID++
	db.conn = &fakeConn{db: db}
	return db.conn, nil
}

func n(v any) string { return fmt.Sprint(v) }

func (db *fakeDB) answer(q string) []Row {
	switch {
	case strings.Contains(q, "events_statements_current"):
		return db.sessions
	case strings.Contains(q, "CONNECTION_ID()") && strings.Contains(q, "threads"):
		return []Row{{"id": n(db.threadID), "conn": n(db.threadID + 1000)}}
	case strings.Contains(q, "max_user_connections"):
		return []Row{{"lim": n(db.limit), "maxc": n(db.maxConnections)}}
	case strings.Contains(q, "performance_schema.users"):
		return []Row{{"n": n(db.inUse)}}
	case strings.Contains(q, "'Threads_connected' LIMIT 1"):
		return []Row{{"n": n(db.status["Threads_connected"])}}
	case strings.Contains(q, "global_status"):
		var rows []Row
		for k, v := range db.status {
			rows = append(rows, Row{"name": k, "val": strconv.FormatFloat(v, 'f', -1, 64)})
		}
		return rows
	case strings.Contains(q, "by_thread_by_event_name"):
		return []Row{{"ps": n(db.ownPS)}}
	case strings.Contains(q, "by_user_by_event_name"):
		return []Row{{"ps": n(db.userPS)}}
	case strings.Contains(q, "events_statements_history"):
		return db.history
	case strings.Contains(q, "INNODB_TRX"):
		return db.trxAge
	case strings.Contains(q, "data_lock_waits"):
		return db.locks
	case strings.Contains(q, "histogram_global"):
		var rows []Row
		for _, h := range db.hist {
			rows = append(rows, Row{"hi": n(h[0]), "n": n(h[1])})
		}
		return rows
	case strings.Contains(q, "summary_by_digest"):
		return db.dgsts
	case strings.Contains(q, "REPLICA STATUS"):
		return db.replica
	}
	panic("unexpected query " + q)
}

type fakeConn struct {
	db           *fakeDB
	dead, closed bool
}

func (c *fakeConn) Query(_ context.Context, q string, _ ...any) ([]Row, error) {
	db := c.db
	db.queries = append(db.queries, q)
	db.clock.t += db.latency
	if c.dead {
		return nil, &mysql.MySQLError{Number: 2013, Message: "Lost connection"}
	}
	for i, f := range db.fail {
		if strings.Contains(q, f.part) {
			db.fail = append(db.fail[:i], db.fail[i+1:]...)
			return nil, f.err
		}
	}
	return db.answer(q), nil
}

func (c *fakeConn) Close() error {
	if !c.closed {
		c.closed = true
		c.db.open--
	}
	return nil
}

func interrupted() error { return &mysql.MySQLError{Number: 3024, Message: "interrupted"} }

type env struct {
	clock *fakeClock
	db    *fakeDB
	s     *Sampler
}

func setup(t *testing.T) env {
	t.Helper()
	c := &fakeClock{}
	db := newFakeDB(c)
	return env{clock: c, db: db, s: New(db.dial, c.now, filepath.Join(t.TempDir(), "no-proc"))}
}

func (e env) run(t *testing.T, seconds, start int) []*Sample {
	t.Helper()
	var out []*Sample
	for i := start; i < start+seconds; i++ {
		e.clock.t = float64(i)
		out = append(out, e.tick(t, float64(i)))
	}
	return out
}

func (e env) tick(t *testing.T, now float64) *Sample {
	t.Helper()
	s, ok := e.s.Sample(t.Context(), now)
	if !ok {
		return nil
	}
	return &s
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

func approx(t *testing.T, want float64, got *float64) {
	t.Helper()
	require.NotNil(t, got)
	assert.InDelta(t, want, *got, 1e-9)
}

// ---- pure functions ----

func TestRate(t *testing.T) {
	assert.Nil(t, rate(100, 5, 1))
	approx(t, 30, rate(100, 160, 2))
	assert.Nil(t, rate(1, 2, 0))
}

func TestHistogramQuantile(t *testing.T) {
	p99 := histogramQuantile(0.99, map[int64]int64{1000: 0, 5000: 0}, map[int64]int64{1000: 98, 5000: 2})
	require.NotNil(t, p99)
	assert.InEpsilon(t, 0.005, *p99, 0.5)
	p50 := histogramQuantile(0.5, map[int64]int64{1000: 0, 5000: 0}, map[int64]int64{1000: 98, 5000: 2})
	require.NotNil(t, p50)
	assert.InEpsilon(t, 0.001, *p50, 0.5)
	assert.Nil(t, histogramQuantile(0.99, map[int64]int64{1000: 5}, map[int64]int64{1000: 5}))
	assert.Nil(t, histogramQuantile(0.99, map[int64]int64{1000: 50}, map[int64]int64{1000: 3}))
}

// ---- modes ----

func TestThreeLateSamplesEnterSlowMode(t *testing.T) {
	e := setup(t)
	e.db.latency = 0.26
	e.run(t, 3, 0)
	assert.Equal(t, ModeSlow, e.s.Mode())
	e.db.latency = 0
	e.clock.t = 299
	assert.Equal(t, ModeSlow, e.tick(t, 299).Mode)
	e.clock.t = 303
	assert.Equal(t, ModeNormal, e.tick(t, 303).Mode)
}

func TestTwoLateSamplesAreNotEnough(t *testing.T) {
	e := setup(t)
	e.db.latency = 0.26
	e.run(t, 2, 0)
	e.db.latency = 0
	e.run(t, 2, 2)
	assert.Equal(t, ModeNormal, e.s.Mode())
}

func TestLowHeadroomEntersSlowMode(t *testing.T) {
	e := setup(t)
	e.db.inUse = 9
	assert.Equal(t, ModeSlow, e.run(t, 1, 0)[0].Mode)
	assert.Equal(t, "low headroom", e.s.SlowReason())
}

func TestUnreadableHeadroomEntersSlowMode(t *testing.T) {
	e := setup(t)
	e.db.fail = append(e.db.fail, failure{"performance_schema.users", interrupted()})
	s := e.run(t, 1, 0)[0]
	assert.Equal(t, ModeSlow, s.Mode)
	assert.Equal(t, "headroom unreadable", e.s.SlowReason())
	assert.True(t, slicesAny(s.Errors, "headroom"))
}

func slicesAny(xs []string, part string) bool {
	for _, x := range xs {
		if strings.Contains(x, part) {
			return true
		}
	}
	return false
}

func TestEnoughHeadroomStaysNormal(t *testing.T) {
	e := setup(t)
	e.db.inUse = 7
	assert.Equal(t, ModeNormal, e.run(t, 1, 0)[0].Mode)
}

func TestOverOnePercentDBTimeEntersSlowMode(t *testing.T) {
	e := setup(t)
	var modes []string
	for i := 0; i < 80; i += 5 {
		e.db.ownPS = int64(i) * 160_000_000_000
		e.clock.t = float64(i)
		e.tick(t, float64(i))
		modes = append(modes, e.s.Mode())
	}
	assert.Equal(t, ModeNormal, modes[0])
	assert.Equal(t, ModeSlow, modes[len(modes)-1])
	assert.Equal(t, "own database time", e.s.SlowReason())
}

func TestCheapSamplerStaysNormal(t *testing.T) {
	e := setup(t)
	for i := 0; i < 130; i += 5 {
		e.db.ownPS = int64(i) * 1_000_000_000
		e.clock.t = float64(i)
		e.tick(t, float64(i))
	}
	assert.Equal(t, ModeNormal, e.s.Mode())
}

func TestSlowModeSamplesEveryTenSeconds(t *testing.T) {
	e := setup(t)
	e.db.inUse = 9
	var got []int
	for i, s := range e.run(t, 25, 0) {
		if s != nil {
			got = append(got, i)
		}
	}
	assert.Equal(t, []int{0, 10, 20}, got)
}

// ---- timing ----

func TestLateTickIsSkippedNotQueued(t *testing.T) {
	e := setup(t)
	assert.NotNil(t, e.tick(t, 0))
	assert.Nil(t, e.tick(t, 0.5))
	e.clock.t = 5
	assert.NotNil(t, e.tick(t, 5))
	assert.Nil(t, e.tick(t, 5.2))
	assert.NotNil(t, e.tick(t, 6))
}

func TestSlowerGroupsRunAtTheirOwnCadence(t *testing.T) {
	e := setup(t)
	e.run(t, 7, 0)
	assert.Equal(t, 7, count(e.db.queries, "global_status WHERE VARIABLE_NAME IN"))
	assert.Equal(t, 2, count(e.db.queries, "histogram_global"))
	assert.Equal(t, 1, count(e.db.queries, "REPLICA STATUS"))
}

// ---- what is queried ----

func TestLockPairsReadOnlyWhenWaiting(t *testing.T) {
	e := setup(t)
	e.run(t, 1, 0)
	assert.Zero(t, count(e.db.queries, "data_lock_waits"))
	e.db.status["Innodb_row_lock_current_waits"] = 2
	e.db.locks = []Row{{"waiting": "7", "blocking": "3", "waiting_trx": "70", "blocking_trx": "30"}}
	s := e.run(t, 1, 1)[0]
	assert.Positive(t, count(e.db.queries, "data_lock_waits"))
	assert.Equal(t, []LockPair{{Waiting: 7, Blocking: 3, WaitingTrx: 70, BlockingTrx: 30}}, s.LockPairs)
}

func TestSQLTextNeverSelected(t *testing.T) {
	e := setup(t)
	e.db.status["Innodb_row_lock_current_waits"] = 1
	e.run(t, 12, 0)
	joined := strings.ToUpper(strings.Join(e.db.queries, " "))
	assert.NotContains(t, joined, "SQL_TEXT")
	assert.NotContains(t, joined, "PROCESSLIST_INFO")
	assert.NotContains(t, strings.ReplaceAll(joined, "INFORMATION", ""), " INFO")
	assert.NotContains(t, joined, "QUERY_SAMPLE_TEXT")
}

func TestEveryQueryHasTimeAndRowLimits(t *testing.T) {
	e := setup(t)
	e.db.status["Innodb_row_lock_current_waits"] = 1
	e.run(t, 12, 0)
	require.NotEmpty(t, e.db.queries)
	for _, q := range e.db.queries {
		if strings.HasPrefix(q, "SHOW REPLICA STATUS") {
			continue
		}
		assert.True(t, strings.HasPrefix(q, "SELECT /*+ MAX_EXECUTION_TIME(200) */"), q)
		assert.True(t, strings.Contains(q, " LIMIT ") || !strings.Contains(q, " FROM "), q)
	}
}

// ---- connection handling ----

func TestReconnectNeverOpensASecondConnection(t *testing.T) {
	e := setup(t)
	for i := range 5 {
		e.clock.t = float64(i)
		e.tick(t, float64(i))
		e.db.conn.dead = true
	}
	assert.Equal(t, 1, e.db.maxOpen)
	assert.GreaterOrEqual(t, e.db.connects, 3)
}

func TestDeadConnectionIsClosedBeforeReconnect(t *testing.T) {
	e := setup(t)
	e.run(t, 1, 0)
	first := e.db.conn
	first.dead = true
	e.run(t, 1, 1)
	assert.True(t, first.closed)
	e.run(t, 1, 2)
	assert.NotSame(t, first, e.db.conn)
	assert.Equal(t, 1, e.db.open)
}

func TestConnectFailureBacksOff(t *testing.T) {
	e := setup(t)
	e.db.connectFailures = 3
	var got []*Sample
	for i := range 12 {
		got = append(got, e.tick(t, float64(i)))
		e.clock.t = float64(i + 1)
	}
	for _, s := range got[:4] {
		assert.Nil(t, s)
	}
	assert.Less(t, e.db.connects, 8)
	recovered := false
	for _, s := range got {
		recovered = recovered || s != nil
	}
	assert.True(t, recovered)
}

func TestReconnectChangesThreadIDAndDeltasAreMissing(t *testing.T) {
	e := setup(t)
	e.db.ownPS, e.db.userPS = 2*ps, 5*ps
	e.run(t, 6, 0)
	e.db.ownPS, e.db.userPS = 3*ps, 6*ps
	first, ok := e.s.ThreadID()
	require.True(t, ok)
	e.db.conn.dead = true
	e.run(t, 1, 6)
	_, ok = e.s.ThreadID()
	assert.False(t, ok)
	s := e.run(t, 1, 7)[0]
	second, ok := e.s.ThreadID()
	require.True(t, ok)
	assert.NotEqual(t, first, second)
	assert.Nil(t, s.OwnDBDelta)
	assert.Nil(t, s.UserDBDelta)
	for _, v := range s.Rates {
		assert.Nil(t, v)
	}
}

func TestKilledQueryDoesNotCrashOrDropConnection(t *testing.T) {
	e := setup(t)
	e.run(t, 1, 0)
	conn := e.db.conn
	e.db.fail = append(e.db.fail, failure{"global_status WHERE", interrupted()})
	s := e.run(t, 1, 1)[0]
	require.NotNil(t, s)
	assert.True(t, slicesAny(s.Errors, "global_status"))
	assert.Nil(t, s.Status)
	assert.Same(t, conn, e.db.conn)
	assert.False(t, conn.closed)
	assert.NotNil(t, e.run(t, 1, 2)[0].Status)
}

func TestLockPairsFailureKeepsStatusAndRates(t *testing.T) {
	e := setup(t)
	e.run(t, 1, 0)
	e.db.status["Innodb_row_lock_current_waits"] = 3
	e.db.status["Questions"] = 1050
	e.db.fail = append(e.db.fail, failure{"data_lock_waits", interrupted()})
	s := e.run(t, 1, 1)[0]
	assert.Nil(t, s.LockPairs)
	assert.True(t, slicesAny(s.Errors, "lock_pairs"))
	assert.InDelta(t, 1050.0, s.Status["Questions"], 1e-9)
	approx(t, 50, s.Rates["Questions"])
	e.db.status["Questions"] = 1100
	approx(t, 50, e.run(t, 1, 2)[0].Rates["Questions"])
}

// ---- free connections ----

func TestFreeConnections(t *testing.T) {
	e := setup(t)
	e.db.inUse = 3
	e.run(t, 1, 0)
	assert.Equal(t, 7, e.s.FreeConnections(t.Context()))
}

func TestFreeConnectionsUnlimited(t *testing.T) {
	e := setup(t)
	e.db.limit, e.db.inUse = 0, 11
	e.db.status["Threads_connected"] = 20
	e.run(t, 1, 0)
	assert.Equal(t, 131, e.s.FreeConnections(t.Context()))
}

func TestFreeConnectionsUnlimitedFloorsAtZero(t *testing.T) {
	e := setup(t)
	e.db.limit = 0
	e.db.status["Threads_connected"] = 160
	e.run(t, 1, 0)
	assert.Equal(t, 0, e.s.FreeConnections(t.Context()))
}

func TestFreeConnectionsUnlimitedUnreadableIsZero(t *testing.T) {
	e := setup(t)
	e.db.limit = 0
	e.run(t, 1, 0)
	e.db.fail = append(e.db.fail, failure{"'Threads_connected' LIMIT 1", interrupted()})
	assert.Equal(t, 0, e.s.FreeConnections(t.Context()))
}

func TestFreeConnectionsBeforeConnectIsZero(t *testing.T) {
	e := setup(t)
	assert.Equal(t, 0, e.s.FreeConnections(t.Context()))
}

func TestFreeConnectionsFailsClosed(t *testing.T) {
	e := setup(t)
	e.run(t, 1, 0)
	e.db.fail = append(e.db.fail, failure{"performance_schema.users", interrupted()})
	assert.Equal(t, 0, e.s.FreeConnections(t.Context()))
	e.db.conn.dead = true
	assert.Equal(t, 0, e.s.FreeConnections(t.Context()))
	assert.Equal(t, 0, e.s.FreeConnections(t.Context()))
}

func TestLimitIsReadOnce(t *testing.T) {
	e := setup(t)
	e.run(t, 3, 0)
	e.s.FreeConnections(t.Context())
	assert.Equal(t, 1, count(e.db.queries, "max_user_connections"))
}

// ---- values ----

func TestUnitsAreSeconds(t *testing.T) {
	e := setup(t)
	e.db.ownPS, e.db.userPS = 3*ps/2, 10*ps
	e.run(t, 1, 0)
	assert.InDelta(t, 1.5, e.s.OwnDBSeconds(), 1e-9)
	assert.InDelta(t, 10.0, e.s.UserDBSeconds(), 1e-9)
}

func TestOwnSecondsAddUpAcrossReconnects(t *testing.T) {
	e := setup(t)
	e.db.ownPS = 2 * ps
	e.run(t, 1, 0)
	e.db.conn.dead = true
	e.run(t, 1, 1)
	assert.InDelta(t, 2.0, e.s.OwnDBSeconds(), 1e-9)
	e.db.ownPS = ps / 2
	e.run(t, 1, 2)
	assert.InDelta(t, 2.5, e.s.OwnDBSeconds(), 1e-9)
}

func TestUserSecondsSurviveOutageAndEpochMarksAReset(t *testing.T) {
	e := setup(t)
	e.db.userPS = 10 * ps
	e.run(t, 1, 0)
	epoch := e.s.UserEpoch()
	e.db.conn.dead = true
	e.run(t, 1, 1)
	assert.InDelta(t, 10.0, e.s.UserDBSeconds(), 1e-9)
	assert.Equal(t, epoch, e.s.UserEpoch())
	e.db.userPS = 12 * ps
	e.run(t, 1, 2)
	assert.InDelta(t, 12.0, e.s.UserDBSeconds(), 1e-9)
	assert.Equal(t, epoch, e.s.UserEpoch())
	e.db.userPS = 3 * ps
	e.run(t, 1, 7)
	assert.InDelta(t, 3.0, e.s.UserDBSeconds(), 1e-9)
	assert.Equal(t, epoch+1, e.s.UserEpoch())
}

func TestFlappingConnectionCannotResetTheOwnCostGuard(t *testing.T) {
	e := setup(t)
	for i := 0; i < 130; i += 5 {
		e.db.ownPS = int64(i%20) * 160_000_000_000
		e.clock.t = float64(i)
		e.tick(t, float64(i))
		if i%20 == 15 {
			e.db.conn.dead = true
		}
	}
	assert.Equal(t, ModeSlow, e.s.Mode())
	assert.Equal(t, "own database time", e.s.SlowReason())
}

func TestDBTimeDeltasAndReset(t *testing.T) {
	e := setup(t)
	e.db.ownPS, e.db.userPS = ps, 4*ps
	assert.Nil(t, e.run(t, 1, 0)[0].OwnDBDelta)
	e.db.ownPS, e.db.userPS = 2*ps, 7*ps
	s := e.run(t, 1, 5)[0]
	approx(t, 1, s.OwnDBDelta)
	approx(t, 3, s.UserDBDelta)
	e.db.userPS = ps
	assert.Nil(t, e.run(t, 1, 10)[0].UserDBDelta)
}

func TestCounterRatesAndReset(t *testing.T) {
	e := setup(t)
	e.run(t, 1, 0)
	e.db.status["Questions"] = 1050
	approx(t, 50, e.run(t, 1, 1)[0].Rates["Questions"])
	e.db.status["Questions"] = 10
	assert.Nil(t, e.run(t, 1, 2)[0].Rates["Questions"])
}

func TestHistogramQuantilesOverWindow(t *testing.T) {
	e := setup(t)
	e.db.hist = [][2]int64{{1_000_000_000, 10}}
	e.run(t, 1, 0)
	e.db.hist = [][2]int64{{1_000_000_000, 108}, {5_000_000_000, 2}}
	s := e.run(t, 1, 5)[0]
	approx(t, 0.001, s.P50)
	approx(t, 0.005, s.P99)
	e.run(t, 1, 10)
	s = e.run(t, 1, 25)[0]
	assert.Nil(t, s.P50)
	assert.Nil(t, s.P99)
}

func TestDigestDeltas(t *testing.T) {
	e := setup(t)
	row := Row{"db": "sbtest", "digest": "abc", "text": "SELECT * FROM `t` WHERE `id` = ?", "n": "10", "ps": n(2 * ps)}
	e.db.dgsts = []Row{row}
	assert.Nil(t, e.run(t, 1, 0)[0].Digests[0].CountDelta)
	e.db.dgsts = []Row{{"db": "sbtest", "digest": "abc", "text": row["text"], "n": "15", "ps": n(3 * ps)}}
	d := e.run(t, 1, 5)[0].Digests[0]
	require.NotNil(t, d.CountDelta)
	assert.Equal(t, int64(5), *d.CountDelta)
	approx(t, 1, d.SecondsDelta)
	assert.True(t, strings.HasSuffix(d.Text, "?"))
}

func TestReplicationEmptyIsNil(t *testing.T) {
	e := setup(t)
	assert.Nil(t, e.run(t, 1, 0)[0].Replication)
}

func TestReplicationRow(t *testing.T) {
	e := setup(t)
	e.db.replica = []Row{{"Replica_IO_Running": "Yes", "Replica_SQL_Running": "Yes", "Seconds_Behind_Source": "7"}}
	r := e.run(t, 1, 0)[0].Replication
	require.NotNil(t, r)
	assert.Equal(t, "Yes", r.IORunning)
	assert.Equal(t, "Yes", r.SQLRunning)
	approx(t, 7, r.LagSeconds)
}

func TestSessionsAndMissingHostSignals(t *testing.T) {
	e := setup(t)
	e.db.sessions = []Row{{"id": "9", "user": "app", "host": "10.0.0.1", "command": "Query", "state": "executing",
		"time": "3", "digest": "d1", "digest_text": "SELECT ?"}}
	s := e.run(t, 1, 0)[0]
	assert.Equal(t, []Session{{ID: 9, User: "app", Host: "10.0.0.1", Command: "Query", State: "executing", TimeS: 3, Digest: "d1", DigestText: "SELECT ?"}}, s.Sessions)
	require.NotNil(t, s.Host)
	assert.Nil(t, s.Host.CPUBusy)
	assert.Nil(t, s.Host.DiskBusy)
	assert.Nil(t, s.Host.MemAvailableBytes)
	assert.Nil(t, s.Host.SwapUsedBytes)
}

func TestHostSignalsFromProc(t *testing.T) {
	dir := t.TempDir()
	write := func(name, text string) {
		require.NoError(t, os.WriteFile(filepath.Join(dir, name), []byte(text), 0o600))
	}
	write("meminfo", "MemTotal:  4096 kB\nMemAvailable:    2048 kB\nSwapTotal:  1000 kB\nSwapFree:  400 kB\n")
	write("stat", "cpu  100 0 100 800 0 0 0 0 0 0\n")
	write("diskstats", "   8       0 sda 1 0 1 0 1 0 1 0 0 100 0 0 0 0 0 0 0\n")
	c := &fakeClock{}
	db := newFakeDB(c)
	s := New(db.dial, c.now, dir)
	first, ok := s.Sample(t.Context(), 0)
	require.True(t, ok)
	approx(t, 2048*1024, first.Host.MemAvailableBytes)
	approx(t, 4096*1024, first.Host.MemTotalBytes)
	approx(t, 600*1024, first.Host.SwapUsedBytes)
	assert.Nil(t, first.Host.CPUBusy)
	write("stat", "cpu  150 0 150 900 0 0 0 0 0 0\n")
	write("diskstats", "   8       0 sda 1 0 1 0 1 0 1 0 0 600 0 0 0 0 0 0 0\n")
	c.t = 5
	second, ok := s.Sample(t.Context(), 5)
	require.True(t, ok)
	approx(t, 0.5, second.Host.CPUBusy)
	approx(t, 0.1, second.Host.DiskBusy)
}

func TestDiskWriteLatencyFromProc(t *testing.T) {
	dir := t.TempDir()
	write := func(text string) {
		require.NoError(t, os.WriteFile(filepath.Join(dir, "diskstats"), []byte(text), 0o600))
	}
	write("   8       0 sda 10 0 80 5 1000 0 8000 500 0 100 0 0 0 0 0 0 0\n" +
		"   8       1 sda1 10 0 80 5 1000 0 8000 500 0 100 0 0 0 0 0 0 0\n" +
		" 259       0 nvme0n1 10 0 80 5 2000 0 9000 900 0 100 0 0 0 0 0 0 0\n" +
		"   8      16 sdb 10 0 80 5 300 0 2000 90 0 100 0 0 0 0 0 0 0\n")
	c := &fakeClock{}
	db := newFakeDB(c)
	s := New(db.dial, c.now, dir)
	first, ok := s.Sample(t.Context(), 0)
	require.True(t, ok)
	assert.Nil(t, first.Host.DiskWriteLatencyMs, "the first read has no interval")

	write("   8       0 sda 10 0 80 5 1100 0 8800 550 0 600 0 0 0 0 0 0 0\n" +
		"   8       1 sda1 10 0 80 5 1001 0 8008 9500 0 600 0 0 0 0 0 0 0\n" +
		" 259       0 nvme0n1 10 0 80 5 2400 0 9400 2900 0 600 0 0 0 0 0 0 0\n" +
		"   8      16 sdb 10 0 80 5 300 0 2000 90 0 600 0 0 0 0 0 0 0\n")
	c.t = 5
	second, ok := s.Sample(t.Context(), 5)
	require.True(t, ok)
	approx(t, 5, second.Host.DiskWriteLatencyMs)

	write("   8       0 sda 10 0 80 5 1100 0 8800 550 0 700 0 0 0 0 0 0 0\n" +
		" 259       0 nvme0n1 10 0 80 5 2400 0 9400 2900 0 700 0 0 0 0 0 0 0\n")
	c.t = 10
	third, ok := s.Sample(t.Context(), 10)
	require.True(t, ok)
	assert.Nil(t, third.Host.DiskWriteLatencyMs, "no disk completed a write in the interval")
}

func TestMaxConnectionsReported(t *testing.T) {
	e := setup(t)
	assert.Equal(t, 151, e.run(t, 1, 0)[0].MaxConnections)
}

func TestLostErrors(t *testing.T) {
	assert.True(t, lost(&mysql.MySQLError{Number: 2013}))
	assert.True(t, lost(mysql.ErrInvalidConn))
	assert.True(t, lost(fmt.Errorf("query: %w", sql.ErrConnDone)))
	assert.True(t, lost(driver.ErrBadConn))
	assert.False(t, lost(interrupted()))
	assert.False(t, lost(errors.New("x")))
}

func TestMonitoringAndControlDigestsLeftOut(t *testing.T) {
	e := setup(t)
	row := func(db, digest, text string) Row {
		return Row{"db": db, "digest": digest, "text": text, "n": "10", "ps": n(2 * ps)}
	}
	e.db.dgsts = []Row{
		row("", "m1", "SELECT `EVENT_NAME` , `COUNT_STAR` FROM `performance_schema` . `events_statements_summary_global_by_event_name`"),
		row("", "m2", "SELECT * FROM `information_schema` . `INNODB_METRICS` WHERE `status` = ?"),
		row("", "m3", "SELECT `user` FROM `mysql` . `user`"),
		row("", "m4", "SELECT * FROM `sys` . `innodb_lock_waits`"),
		row("", "m5", "SELECT * FROM `PERFORMANCE_SCHEMA` . `threads`"),
		row("", "c1", "BEGIN"),
		row("", "c2", "COMMIT"),
		row("", "c3", "rollback"),
		row("", "c4", "START TRANSACTION"),
		row("", "c5", "SET `autocommit` = ?"),
		row("", "c6", "SHOW GLOBAL STATUS"),
		row("", "c7", "SELECT @@`version_comment` LIMIT ?"),
		row("", "c8", "SELECT /*+ MAX_EXECUTION_TIME (?) */ @@`session` . `max_user_connections`"),
		row("sys", "s1", "SELECT * FROM `x$ps_digest_avg_latency_distribution`"),
		row("performance_schema", "s2", "SELECT * FROM `threads`"),
		row("sbtest", "app1", "UPDATE `sbtest1` SET `k` = `k` + ? WHERE `id` = ?"),
		row("sbtest", "app2", "SELECT `c` FROM `sbtest1` WHERE `id` = ?"),
		row("sbtest", "app3", "SETTLE_ACCOUNTS"),
		row("", "app4", "SELECT * FROM `myapp` . `mysql_jobs`"),
	}
	var got []string
	for _, d := range e.run(t, 1, 0)[0].Digests {
		got = append(got, d.Digest)
	}
	assert.Equal(t, []string{"app1", "app2", "app3", "app4"}, got)
}

func TestDigestQueryLeavesOutMonitoringInSQL(t *testing.T) {
	q := queries["digests"]
	for _, part := range []string{"NOT LIKE 'BEGIN%'", "NOT LIKE '%performance\\_schema%'", "NOT LIKE '%`mysql` .%'",
		"SCHEMA_NAME NOT IN ('performance_schema','information_schema','mysql','sys')"} {
		assert.Contains(t, q, part, "the LIMIT is not spent on statements the sampler would drop")
	}
}

func i64(v int64) *int64 { return &v }

func lockWait(e env) {
	e.db.status["Innodb_row_lock_current_waits"] = 2
	e.db.locks = []Row{{"waiting": "7", "blocking": "3", "waiting_trx": "70", "blocking_trx": "30"}}
}

func hist(thread, ev, nesting, trx int, digest, text string) Row {
	r := Row{"thread": n(thread), "ev": n(ev), "nesting": n(nesting), "digest": digest, "digest_text": text}
	if trx > 0 {
		r["trx_event"] = n(trx)
	}
	return r
}

func TestBlockerLastStatementOfItsOpenTransaction(t *testing.T) {
	e := setup(t)
	lockWait(e)
	e.db.history = []Row{
		hist(3, 60, 50, 50, "dc", "COMMIT"),
		hist(3, 59, 50, 50, "ds", "SET `autocommit` = ?"),
		hist(3, 58, 50, 50, "du", "UPDATE `t` SET `v` = ? WHERE `id` = ?"),
		hist(3, 57, 50, 50, "di", "INSERT INTO `t` VALUES (?)"),
		hist(3, 40, 30, 50, "dold", "DELETE FROM `t`"),
	}
	e.db.trxAge = []Row{{"thread": "3", "age": "42"}}
	s := e.run(t, 1, 0)[0]
	assert.Equal(t, []Blocker{{ThreadID: 3, Digest: "du", DigestText: "UPDATE `t` SET `v` = ? WHERE `id` = ?", TrxAgeS: i64(42)}},
		s.Blockers)
	assert.Equal(t, []LockPair{{Waiting: 7, Blocking: 3, WaitingTrx: 70, BlockingTrx: 30}}, s.LockPairs)
}

func TestBlockerWithoutTransactionEventsUsesItsLastStatement(t *testing.T) {
	e := setup(t)
	lockWait(e)
	e.db.history = []Row{hist(3, 9, 0, 0, "db", "BEGIN"), hist(3, 8, 0, 0, "du", "UPDATE `t` SET `v` = ?")}
	s := e.run(t, 1, 0)[0]
	assert.Equal(t, []Blocker{{ThreadID: 3, Digest: "du", DigestText: "UPDATE `t` SET `v` = ?"}}, s.Blockers)
}

func TestBlockerWithNoStatementInItsTransactionHasOnlyItsAge(t *testing.T) {
	e := setup(t)
	lockWait(e)
	e.db.history = []Row{hist(3, 9, 5, 50, "db", "BEGIN"), hist(3, 8, 7, 50, "du", "UPDATE `t` SET `v` = ?")}
	e.db.trxAge = []Row{{"thread": "3", "age": "8"}}
	s := e.run(t, 1, 0)[0]
	assert.Equal(t, []Blocker{{ThreadID: 3, TrxAgeS: i64(8)}}, s.Blockers, "a statement of an earlier transaction is not named")
}

func TestBlockersReadOnlyWhileWaitingAndEveryFiveSeconds(t *testing.T) {
	e := setup(t)
	e.run(t, 3, 0)
	assert.Zero(t, count(e.db.queries, "events_statements_history"))
	lockWait(e)
	e.db.history = []Row{hist(3, 8, 0, 0, "du", "UPDATE `t` SET `v` = ?")}
	got := e.run(t, 6, 3)
	assert.Equal(t, 2, count(e.db.queries, "events_statements_history"))
	assert.Equal(t, 2, count(e.db.queries, "INNODB_TRX"))
	assert.NotEmpty(t, got[0].Blockers)
	assert.Empty(t, got[1].Blockers)
	assert.NotEmpty(t, got[5].Blockers)
}

func TestBlockerReadFailuresKeepLockPairs(t *testing.T) {
	e := setup(t)
	lockWait(e)
	e.db.history = []Row{hist(3, 8, 0, 0, "du", "UPDATE `t` SET `v` = ?")}
	e.db.fail = append(e.db.fail, failure{"INNODB_TRX", &mysql.MySQLError{Number: 1227, Message: "denied"}})
	s := e.run(t, 1, 0)[0]
	assert.Len(t, s.LockPairs, 1)
	assert.Equal(t, []Blocker{{ThreadID: 3, Digest: "du", DigestText: "UPDATE `t` SET `v` = ?"}}, s.Blockers)
	assert.True(t, slicesAny(s.Errors, "blockers"))
}

func TestBlockerPrefersTheStatementThatTookLocks(t *testing.T) {
	e := setup(t)
	lockWait(e)
	e.db.history = []Row{
		hist(3, 9, 50, 50, "dsel", "SELECT COUNT ( * ) FROM `t`"),
		hist(3, 8, 50, 50, "du", "UPDATE `t` SET `v` = ? WHERE `id` = ?"),
		hist(3, 7, 50, 50, "dfu", "SELECT * FROM `t` WHERE `id` = ? FOR UPDATE"),
		hist(4, 9, 60, 60, "dsel", "SELECT COUNT ( * ) FROM `t`"),
		hist(5, 9, 70, 70, "dsel2", "SELECT `v` FROM `t` WHERE `id` = ?"),
		hist(5, 8, 70, 70, "dlock", "select * from `t` where `id` = ? for share"),
	}
	e.db.locks = append(e.db.locks, Row{"waiting": "8", "blocking": "4"}, Row{"waiting": "9", "blocking": "5"})
	got := e.run(t, 1, 0)[0].Blockers
	require.Len(t, got, 3)
	assert.Equal(t, "du", got[0].Digest, "the newest lock-taking statement")
	assert.Equal(t, "dsel", got[1].Digest, "else the newest statement")
	assert.Equal(t, "dlock", got[2].Digest)
}
