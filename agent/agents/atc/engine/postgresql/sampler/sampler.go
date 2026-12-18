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

// Package sampler reads one local PostgreSQL service every second over one read-only connection (spec 7.3).
//
// The 1 s sample is two queries; settings are read every 60 s. The sampler slows to every 10 s for 5 minutes
// when three samples in a row are late or its own query time is over 1% of one core over a minute.
package sampler

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"errors"
	"io"
	"net"
	"strconv"
	"sync"

	"github.com/lib/pq"
	"github.com/lib/pq/pqerror"

	"github.com/percona/pmm/agent/agents/atc/host"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// Sampler modes.
const (
	ModeNormal = "normal"
	ModeSlow   = "slow"
)

const (
	lateS         = 0.2
	lateStreak    = 3
	normalS       = 1.0
	slowS         = 10.0
	slowForS      = 300.0
	groupSlackS   = 0.5
	every5S       = 5.0
	every60S      = 60.0
	ownWindowS    = 60.0
	ownLimit      = 0.01
	backoffFirstS = 1.0
	backoffMaxS   = 30.0
	eps           = 1e-6
)

// Activity is the client backends of other users, from pg_stat_activity; ClientBackends counts every client backend.
type Activity struct {
	Active, Total, LockWaiters, IdleInXact int
	OldestXactAgeS                         *float64
	ClientBackends                         int
}

// Settings are the connection limits of the server.
type Settings struct {
	MaxConnections, Reserved int
}

// Readings are the PostgreSQL readings of one tick; a field is nil when its group failed or has no valid value.
type Readings struct {
	Activity *Activity
	Rates    map[string]*float64
	Settings *Settings
}

// Size estimates the bytes the readings take in memory.
func (r *Readings) Size() int {
	return 96 + 48*len(r.Rates)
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

	mu           sync.Mutex
	conn         Conn
	nextConnect  float64
	backoff      float64
	nextDue      *float64
	mode         string
	slowReason   string
	slowUntil    float64
	late         int
	settings     *Settings
	backends     *int
	own          float64
	ownWindow    []timed[float64]
	lastRun      map[string]float64
	prevCounters *timed[map[string]float64]
}

// New returns a sampler that connects with dial, reads time from clock (seconds) and host signals under procRoot.
func New(dial Dialer, clock func() float64, procRoot string) *Sampler {
	s := &Sampler{dial: dial, clock: clock, host: host.NewReader(procRoot), backoff: backoffFirstS, mode: ModeNormal}
	s.resetState()
	return s
}

func (s *Sampler) resetState() {
	s.lastRun = make(map[string]float64)
	s.prevCounters = nil
	s.settings, s.backends = nil, nil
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

func (s *Sampler) q(ctx context.Context, label string) ([]Row, error) {
	if s.conn == nil {
		return nil, errNotConnected
	}
	t0 := s.clock()
	rows, err := s.conn.Query(ctx, queries[label])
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
		s.backoff = min(s.backoff*2, backoffMaxS)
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
		{"database", normalS, s.readDatabase},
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
	rows, err := s.q(ctx, "settings")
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
	s.settings = &Settings{MaxConnections: int(maxConns), Reserved: int(reserved)}
	return nil
}

func (s *Sampler) readActivity(ctx context.Context, _ float64, out *frame) error {
	rows, err := s.q(ctx, "activity")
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
	rows, err := s.q(ctx, "database")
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
