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
	"database/sql/driver"
	"errors"
	"path/filepath"
	"strings"
	"testing"

	"github.com/lib/pq"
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
		settings: Row{"max_connections": int64(100), "reserved": int64(3)},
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
}

func setup(t *testing.T) env {
	t.Helper()
	c := &fakeClock{}
	db := newFakeDB(c)
	return env{clock: c, db: db, s: New(db.dial, c.now, filepath.Join(t.TempDir(), "no-proc"))}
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
	assert.Equal(t, Settings{MaxConnections: 100, Reserved: 3}, *s.Settings)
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
	var modes []string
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
	for _, q := range queries {
		assert.NotContains(t, q, ".query")
		assert.NotRegexp(t, `\bquery\b`, q)
	}
}
