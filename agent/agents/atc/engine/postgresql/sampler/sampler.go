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

// Package sampler reads one local PostgreSQL service every second over one read-only connection (spec 7.3).
//
// The 1 s sample is two queries, plus a lock waits query on a tick with lock waiters; settings are read every 60 s,
// pg_stat_statements and replication every 5 s. The sampler slows to every 10 s for 5 minutes
// when three samples in a row are late or its own query time is over 1% of one core over a minute.
package sampler

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"errors"
	"fmt"
	"io"
	"net"
	"strconv"
	"sync"
	"time"

	"github.com/lib/pq"
	"github.com/lib/pq/pqerror"
	"github.com/sirupsen/logrus"

	"github.com/percona/pmm/agent/agents/atc/host"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// Sampler modes.
const (
	ModeNormal = "normal"
	ModeSlow   = "slow"
)

const (
	lateS       = 0.2
	lateStreak  = 3
	normalS     = 1.0
	slowS       = 10.0
	slowForS    = 300.0
	groupSlackS = 0.5
	every5S     = 5.0
	every60S    = 60.0
	// Two of the 5 s reads; past that the reading is too old to stand for this second.
	replicationCarryS = 10.0
	ownWindowS        = 60.0
	ownLimit          = 0.01
	backoffFirstS     = 1.0
	backoffMaxS       = 30.0
	eps               = 1e-6
	statementsOff     = 10 * time.Minute
)

// Activity is the client backends of other users, from pg_stat_activity; ClientBackends counts every client backend.
type Activity struct {
	Active, Total, LockWaiters, IdleInXact int
	OldestXactAgeS                         *float64
	ClientBackends                         int
}

// Settings are the connection limits and the server_version_num of the server;
// Reserved is superuser_reserved_connections plus, from PostgreSQL 16, reserved_connections.
type Settings struct {
	MaxConnections, Reserved int
	Version                  int
}

// Wait is one session waiting for a lock and one session it waits on; a query id is "" when unknown.
type Wait struct {
	WaitingPID, BlockingPID                        int32
	WaitingQueryID, BlockingQueryID, BlockingState string
	WaitS, BlockingXactAgeS                        *float64
}

// Statement is one pg_stat_statements entry with its change since the previous read; deltas are nil when unknown.
type Statement struct {
	QueryID, Text string
	CallsDelta    *int64
	SecondsDelta  *float64
	RowsDelta     *int64
}

// Replication is the standby state of the server.
// ApplyDelayS is recovery_min_apply_delay in seconds; ReceiverExpected is true when a primary_conninfo is set or unreadable.
type Replication struct {
	InRecovery, Streaming, ReceiverExpected bool
	LagS                                    *float64
	ApplyDelayS                             float64
}

// Readings are the PostgreSQL readings of one tick; a field is nil when its group failed, was not due or has no value.
type Readings struct {
	Activity    *Activity
	Rates       map[string]*float64
	Settings    *Settings
	Waits       []Wait
	Statements  []Statement
	MeanMs      *float64
	Replication *Replication
}

// Size estimates the bytes the readings take in memory.
func (r *Readings) Size() int {
	n := baseBytes + 48*len(r.Rates) + waitBytes*len(r.Waits)
	for _, st := range r.Statements {
		n += statementBytes + len(st.QueryID) + len(st.Text)
	}
	return n
}

// Of returns the PostgreSQL readings of s, or nil when it has none.
func Of(s sample.Sample) *Readings {
	r, _ := s.DB.(*Readings)
	return r
}

// frame is a sample being filled in together with its PostgreSQL readings.
type frame struct {
	sample.Sample

	db Readings
}

type timed[T any] struct {
	t float64
	v T
}

// Sampler samples one PostgreSQL service; it is safe for use from several goroutines.
type Sampler struct {
	dial  Dialer
	clock func() float64
	host  *host.Reader

	mu            sync.Mutex
	conn          Conn
	nextConnect   float64
	backoff       float64
	nextDue       *float64
	mode          string
	slowReason    string
	slowUntil     float64
	late          int
	settings      *Settings
	backends      *int
	replication   *Replication
	replicationAt float64
	own           float64
	ownWindow     []timed[float64]
	lastRun       map[string]float64
	prevCounters  *timed[map[string]float64]
	prevStmts     map[string]stmtCounters
	stmtsOff      float64
	stmtsFailing  bool
	l             *logrus.Entry
}

// stmtCounters are the cumulative pg_stat_statements counters of one query id.
type stmtCounters struct {
	calls, rows int64
	ms          float64
}

// New returns a sampler that connects with dial, reads time from clock (seconds) and host signals under procRoot, and logs to l.
// A nil l logs to the standard logger.
func New(dial Dialer, clock func() float64, procRoot string, l *logrus.Entry) *Sampler {
	if l == nil {
		l = logrus.NewEntry(logrus.StandardLogger())
	}
	s := &Sampler{dial: dial, clock: clock, host: host.NewReader(procRoot), backoff: backoffFirstS, mode: ModeNormal, l: l}
	s.resetState()
	return s
}

func (s *Sampler) resetState() {
	s.lastRun = make(map[string]float64)
	s.prevCounters = nil
	s.prevStmts = nil
	s.settings, s.backends = nil, nil
	s.replication, s.replicationAt = nil, 0
}

// Mode returns the current mode.
func (s *Sampler) Mode() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.mode
}

// SlowReason says why the sampler is slow, or "" when normal.
func (s *Sampler) SlowReason() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.slowReason
}

// OwnDBSeconds is the wall time of all the sampler's queries so far; it never decreases.
func (s *Sampler) OwnDBSeconds() float64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.own
}

// Close closes the connection.
func (s *Sampler) Close() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.drop()
}

// FreeConnections returns max_connections less the reserved slots and all client backends last read; -1 when unknown.
func (s *Sampler) FreeConnections(_ context.Context) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.free()
}

func (s *Sampler) free() int {
	if s.conn == nil || s.settings == nil || s.backends == nil {
		return -1
	}
	return max(0, s.settings.MaxConnections-s.settings.Reserved-*s.backends)
}

func lost(err error) bool {
	pe, ok := errors.AsType[*pq.Error](err)
	if ok {
		return pe.Code.Class() == pqerror.ClassConnectionException || pe.Fatal()
	}
	var ne net.Error
	return errors.Is(err, driver.ErrBadConn) || errors.Is(err, sql.ErrConnDone) || errors.Is(err, io.EOF) ||
		errors.Is(err, io.ErrUnexpectedEOF) || errors.As(err, &ne) || errors.Is(err, errNotConnected)
}

var errNotConnected = errors.New("not connected")

func (s *Sampler) drop() {
	conn := s.conn
	s.conn = nil
	s.resetState()
	if conn != nil {
		_ = conn.Close()
	}
}

func (s *Sampler) q(ctx context.Context, stmt string) ([]Row, error) {
	if s.conn == nil {
		return nil, errNotConnected
	}
	t0 := s.clock()
	rows, err := s.conn.Query(ctx, stmt)
	s.own += max(0, s.clock()-t0)
	if err != nil && lost(err) {
		s.drop()
	}
	return rows, err
}

func (s *Sampler) ensureConnection(ctx context.Context) bool {
	if s.conn != nil {
		return true
	}
	now := s.clock()
	if now < s.nextConnect {
		return false
	}
	conn, err := s.dial(ctx)
	if err != nil {
		s.nextConnect = now + s.backoff
		s.backoff = min(s.backoff*backoffFactor, backoffMaxS)
		return false
	}
	s.conn = conn
	s.backoff = backoffFirstS
	s.resetState()
	return true
}

func (s *Sampler) due(name string, period, now float64) bool {
	if s.mode == ModeSlow {
		period = max(period, slowS)
	}
	last, ok := s.lastRun[name]
	return !ok || now-last >= period-groupSlackS
}

// Sample runs one tick at now (seconds); false when not due (late ticks are skipped) or PostgreSQL is unreachable.
func (s *Sampler) Sample(ctx context.Context, now float64) (sample.Sample, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.nextDue != nil && now < *s.nextDue-eps {
		return sample.Sample{}, false
	}
	if s.mode == ModeSlow && now >= s.slowUntil {
		s.mode, s.slowReason, s.late = ModeNormal, "", 0
	}
	interval := normalS
	if s.mode == ModeSlow {
		interval = slowS
	}
	due := now
	if s.nextDue != nil {
		due = *s.nextDue
	}
	due += interval
	for due <= now+eps {
		due += interval
	}
	s.nextDue = &due
	if !s.ensureConnection(ctx) {
		return sample.Sample{}, false
	}
	return s.measure(ctx, now), true
}

type step struct {
	name   string
	period float64
	read   func(ctx context.Context, now float64, out *frame) error
}

func (s *Sampler) measure(ctx context.Context, now float64) sample.Sample {
	t0, own0 := s.clock(), s.own
	out := &frame{}
	out.Time = now
	steps := []step{
		{"settings", every60S, s.readSettings},
		{"activity", normalS, s.readActivity},
		{"locks", normalS, s.readLocks},
		{"database", normalS, s.readDatabase},
		{"statements", every5S, s.readStatements},
		{"replication", every5S, s.readReplication},
		{"host", every5S, s.readHost},
	}
	for _, st := range steps {
		if !s.due(st.name, st.period, now) {
			continue
		}
		s.lastRun[st.name] = now
		s.attempt(ctx, st.name, st.read, now, out)
	}
	if s.settings != nil {
		out.db.Settings = new(*s.settings)
		out.MaxConnections = s.settings.MaxConnections
	}
	if s.replication != nil && now-s.replicationAt <= replicationCarryS {
		out.db.Replication = new(*s.replication)
		if s.replication.LagS != nil {
			out.db.Replication.LagS = new(*s.replication.LagS)
		}
	}
	if out.db.Activity != nil && s.free() >= 0 {
		out.FreeConnections = new(s.free())
	}
	out.OwnDBDelta = new(s.own - own0)
	s.ownWindow = append(s.ownWindow, timed[float64]{t: now, v: s.own})
	out.Duration = s.clock() - t0
	s.updateMode(now, out.Duration)
	out.Mode = s.mode
	out.DB = &out.db
	return out.Sample
}

func (s *Sampler) attempt(ctx context.Context, name string, read func(context.Context, float64, *frame) error, now float64, out *frame) {
	err := read(ctx, now, out)
	if err != nil {
		out.Errors = append(out.Errors, name+": "+err.Error())
	}
}

func (s *Sampler) updateMode(now, duration float64) {
	if duration > lateS {
		s.late++
	} else {
		s.late = 0
	}
	reason := ""
	switch {
	case s.late >= lateStreak:
		reason = "late samples"
	case s.ownOverLimit(now):
		reason = "own database time"
	}
	if reason != "" && s.mode == ModeNormal {
		s.mode, s.slowReason = ModeSlow, reason
		s.slowUntil, s.late = now+slowForS, 0
		s.ownWindow = nil
		next := now + slowS
		s.nextDue = &next
	}
}

func (s *Sampler) ownOverLimit(now float64) bool {
	var base *timed[float64]
	for len(s.ownWindow) > 0 && now-s.ownWindow[0].t >= ownWindowS {
		b := s.ownWindow[0]
		base = &b
		s.ownWindow = s.ownWindow[1:]
	}
	if base == nil {
		return false
	}
	s.ownWindow = append([]timed[float64]{*base}, s.ownWindow...)
	return (s.own-base.v)/(now-base.t) > ownLimit
}

func (s *Sampler) readSettings(ctx context.Context, _ float64, _ *frame) error {
	rows, err := s.q(ctx, queries["settings"])
	if err != nil {
		return err
	}
	if len(rows) == 0 {
		return errors.New("no settings")
	}
	maxConns, ok1 := num(rows[0]["max_connections"])
	reserved, ok2 := num(rows[0]["reserved"])
	if !ok1 || !ok2 {
		return errors.New("unreadable settings")
	}
	version, ok := num(rows[0]["server_version_num"])
	if !ok {
		return errors.New("unreadable server version")
	}
	s.settings = &Settings{MaxConnections: int(maxConns), Reserved: int(reserved), Version: int(version)}
	return nil
}

func (s *Sampler) readActivity(ctx context.Context, _ float64, out *frame) error {
	rows, err := s.q(ctx, queries["activity"])
	if err != nil {
		return err
	}
	if len(rows) == 0 {
		return errors.New("no activity")
	}
	r := rows[0]
	a := &Activity{
		Active: integer(r["active"]), Total: integer(r["total"]),
		LockWaiters: integer(r["lock_waiters"]), IdleInXact: integer(r["idle_in_xact"]),
		ClientBackends: integer(r["client_backends"]),
	}
	age, ok := num(r["oldest_xact_age_s"])
	if ok {
		a.OldestXactAgeS = new(max(0, age))
	}
	s.backends = new(a.ClientBackends)
	out.db.Activity = a
	return nil
}

func (s *Sampler) readDatabase(ctx context.Context, now float64, out *frame) error {
	rows, err := s.q(ctx, queries["database"])
	if err != nil {
		return err
	}
	if len(rows) == 0 {
		return errors.New("no database statistics")
	}
	cur := make(map[string]float64, len(Counters))
	for _, k := range Counters {
		v, ok := num(rows[0][k])
		if ok {
			cur[k] = v
		}
	}
	prev := s.prevCounters
	s.prevCounters = &timed[map[string]float64]{t: now, v: cur}
	rates := make(map[string]*float64, len(Counters))
	for _, k := range Counters {
		rates[k] = nil
		c, ok := cur[k]
		if !ok || prev == nil {
			continue
		}
		p, ok := prev.v[k]
		if ok {
			rates[k] = rate(p, c, now-prev.t)
		}
	}
	out.db.Rates = rates
	return nil
}

func (s *Sampler) readLocks(ctx context.Context, _ float64, out *frame) error {
	if out.db.Activity == nil || out.db.Activity.LockWaiters == 0 || s.settings == nil {
		return nil
	}
	rows, err := s.q(ctx, locksQuery(s.settings.Version/majorVersionDiv))
	if err != nil {
		return err
	}
	waits := make([]Wait, 0, len(rows))
	for _, r := range rows {
		waits = append(waits, Wait{
			WaitingPID: pid(r["waiting_pid"]), BlockingPID: pid(r["blocking_pid"]),
			WaitingQueryID: id(r["waiting_query_id"]), BlockingQueryID: id(r["blocking_query_id"]),
			BlockingState: text(r["blocking_state"]),
			WaitS:         nonNegative(r["wait_s"]), BlockingXactAgeS: nonNegative(r["blocking_xact_age_s"]),
		})
	}
	out.db.Waits = waits
	return nil
}

func (s *Sampler) readStatements(ctx context.Context, now float64, out *frame) error {
	if now < s.stmtsOff {
		return nil
	}
	rows, err := s.q(ctx, statementsQuery)
	if err != nil {
		s.logStatementsFailure(err)
		pe, ok := errors.AsType[*pq.Error](err)
		if ok && (pe.Code == "42P01" || pe.Code == "55000") {
			s.stmtsOff = now + statementsOff.Seconds()
			return fmt.Errorf("pg_stat_statements is not available, not read for %s: %w", statementsOff, err)
		}
		return err
	}
	stmts := make([]Statement, 0, len(rows))
	cur := make(map[string]stmtCounters, len(rows))
	var calls int64
	var seconds float64
	for _, r := range rows {
		qid := id(r["queryid"])
		if qid == "" {
			continue
		}
		ms, _ := num(r["total_exec_time"])
		c := stmtCounters{calls: int64(integer(r["calls"])), rows: int64(integer(r["rows"])), ms: ms}
		cur[qid] = c
		st := Statement{QueryID: qid, Text: text(r["query"])}
		p, ok := s.prevStmts[qid]
		if ok && c.calls >= p.calls && c.ms >= p.ms && c.rows >= p.rows {
			st.CallsDelta = new(c.calls - p.calls)
			st.SecondsDelta = new((c.ms - p.ms) / msPerS)
			st.RowsDelta = new(c.rows - p.rows)
			calls += *st.CallsDelta
			seconds += *st.SecondsDelta
		}
		stmts = append(stmts, st)
	}
	s.stmtsFailing = false
	s.prevStmts = cur
	out.db.Statements = stmts
	if calls > 0 {
		out.db.MeanMs = new(seconds * 1000 / float64(calls))
	}
	return nil
}

// logStatementsFailure warns once per run of failed pg_stat_statements reads; a successful read re-arms it.
func (s *Sampler) logStatementsFailure(err error) {
	if s.stmtsFailing {
		return
	}
	s.stmtsFailing = true
	s.l.Warnf("Incident capture cannot read pg_stat_statements; statement text and deltas are missing until it can: %s.", err)
}

func (s *Sampler) readReplication(ctx context.Context, now float64, _ *frame) error {
	s.replication = nil
	rows, err := s.q(ctx, queries["replication"])
	if err != nil {
		return err
	}
	if len(rows) == 0 {
		return errors.New("no recovery state")
	}
	r := rows[0]
	inRecovery, _ := r["in_recovery"].(bool)
	if !inRecovery {
		return nil
	}
	s.replicationAt = now
	delay, _ := num(r["apply_delay_s"])
	expected, _ := r["receiver_expected"].(bool)
	s.replication = &Replication{
		InRecovery: true, Streaming: text(r["receiver_status"]) == "streaming", ReceiverExpected: expected,
		LagS: nonNegative(r["lag_s"]), ApplyDelayS: max(0, delay),
	}
	return nil
}

func (s *Sampler) readHost(_ context.Context, now float64, out *frame) error {
	h, err := s.host.Read(now)
	out.Host = h
	return err
}

// num converts a numeric column as lib/pq returns it (int64, float64, or numeric as text); false for NULL.
func num(v any) (float64, bool) {
	switch x := v.(type) {
	case int64:
		return float64(x), true
	case int32:
		return float64(x), true
	case int:
		return float64(x), true
	case float64:
		return x, true
	case float32:
		return float64(x), true
	case []byte:
		return parse(string(x))
	case string:
		return parse(x)
	}
	return 0, false
}

func parse(s string) (float64, bool) {
	f, err := strconv.ParseFloat(s, 64)
	return f, err == nil
}

// id formats a bigint identifier column as text without going through float64; "" for NULL.
func id(v any) string {
	switch x := v.(type) {
	case int64:
		return strconv.FormatInt(x, 10)
	case int32:
		return strconv.FormatInt(int64(x), 10)
	case int:
		return strconv.Itoa(x)
	case []byte, string:
		n, err := strconv.ParseInt(text(x), 10, 64)
		if err == nil {
			return strconv.FormatInt(n, 10)
		}
	}
	return ""
}

// text returns a text column as a string; "" for NULL.
func text(v any) string {
	switch x := v.(type) {
	case string:
		return x
	case []byte:
		return string(x)
	}
	return ""
}

func nonNegative(v any) *float64 {
	f, ok := num(v)
	if !ok {
		return nil
	}
	return new(max(0, f))
}

func pid(v any) int32 {
	f, _ := num(v)
	return int32(f)
}

func integer(v any) int {
	f, _ := num(v)
	return int(f)
}

func rate(prev, cur, dt float64) *float64 {
	if dt <= 0 || cur < prev {
		return nil
	}
	return new((cur - prev) / dt)
}

// Estimated bytes of the fixed part of the readings and of one statement, the backoff growth factor, the divisor from
// server_version_num to the major version, and the milliseconds in a second.
const (
	baseBytes       = 160
	statementBytes  = 112
	backoffFactor   = 2
	majorVersionDiv = 10000
	msPerS          = 1000
	waitBytes       = 96
)
