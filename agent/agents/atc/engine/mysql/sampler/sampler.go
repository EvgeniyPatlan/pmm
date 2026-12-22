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

// Package sampler reads one local MySQL service every second over one connection (spec 7.3).
//
// Every SELECT has MAX_EXECUTION_TIME(200) and a LIMIT; statement text is never read, only digests.
// The sampler slows to every 10 s for 5 minutes when it is late, short of connections, or costs over
// 1% of one core. Ported from the pmm-capture-lab spike (spike/sampler.py) with its tests.
package sampler

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"errors"
	"fmt"
	"io"
	"net"
	"slices"
	"sort"
	"strconv"
	"sync"

	"github.com/go-sql-driver/mysql"

	"github.com/percona/pmm/agent/agents/atc/host"
	"github.com/percona/pmm/agent/agents/atc/sample"
)

// Sampler modes.
const (
	ModeNormal = "normal"
	ModeSlow   = "slow"
)

const (
	lateS            = 0.2
	lateStreak       = 3
	normalS          = 1.0
	slowS            = 10.0
	slowForS         = 300.0
	groupSlackS      = 0.5
	every5S          = 5.0
	every10S         = 10.0
	histogramWindowS = 15.0
	ownWindowS       = 60.0
	ownLimit         = 0.01
	minFreeConns     = 2
	backoffFirstS    = 1.0
	backoffMaxS      = 30.0
	pico             = 1e12
	eps              = 1e-6
)

var lostCodes = []uint16{1053, 1927, 2002, 2003, 2006, 2013, 2055}

// Session is one active foreground session; Host has no port.
type Session struct {
	ID         int64
	ThreadID   int64
	User       string
	Host       string
	Command    string
	State      string
	TimeS      int64
	Digest     string
	DigestText string
}

// LockPair is one row-lock wait: the waiting and blocking threads and transactions.
type LockPair struct {
	Waiting, Blocking, WaitingTrx, BlockingTrx int64
}

// Blocker is what was read of a thread that holds row locks others wait for: the last statement of its open
// transaction (empty when none is known) and the transaction's age in seconds (nil when unreadable).
// ThreadID stays in the local record; it is never exported.
type Blocker struct {
	ThreadID           int64
	Digest, DigestText string
	TrxAgeS            *int64
}

// Digest is one statement digest of the application with its change since the previous read; deltas are nil without a
// valid previous read. Monitoring reads and transaction-control statements are left out (see internal).
type Digest struct {
	Schema, Digest, Text string
	CountDelta           *int64
	SecondsDelta         *float64
}

// Replication is the replica state; nil in a Sample when the server is not a replica.
type Replication struct {
	IORunning, SQLRunning string
	LagSeconds            *float64
}

// Status is the MySQL readings of one tick; a field is nil when its group was not due, failed, or has no valid delta.
type Status struct {
	Status      map[string]float64
	Rates       map[string]*float64
	Sessions    []Session
	LockPairs   []LockPair
	Blockers    []Blocker
	P50, P99    *float64
	Digests     []Digest
	Replication *Replication
}

// Size estimates the bytes the readings take in memory.
func (st *Status) Size() int {
	n := entryBytes*(len(st.Status)+len(st.Rates)) + lockPairBytes*len(st.LockPairs)
	for _, x := range st.Sessions {
		n += 96 + len(x.User) + len(x.Host) + len(x.Command) + len(x.State) + len(x.Digest) + len(x.DigestText)
	}
	for _, b := range st.Blockers {
		n += entryBytes + len(b.Digest) + len(b.DigestText)
	}
	for _, d := range st.Digests {
		n += 64 + len(d.Schema) + len(d.Digest) + len(d.Text)
	}
	return n
}

// Of returns the MySQL readings of s, or nil when it has none.
func Of(s sample.Sample) *Status {
	st, _ := s.DB.(*Status)
	return st
}

// frame is a sample being filled in together with its MySQL readings.
type frame struct {
	sample.Sample

	db Status
}

type timed[T any] struct {
	t float64
	v T
}

// Sampler samples one MySQL service; it is safe for use from several goroutines.
type Sampler struct {
	dial  Dialer
	clock func() float64
	host  *host.Reader

	mu          sync.Mutex
	conn        Conn
	threadID    int64
	nextConnect float64
	backoff     float64
	nextDue     *float64
	mode        string
	slowReason  string
	slowUntil   float64
	late        int
	limit       *int
	maxConns    int
	unlimited   bool
	free        *int
	own, userS  float64
	userEpoch   int
	ownWindow   []timed[float64]
	lastRun     map[string]float64
	prevStatus  *timed[map[string]float64]
	prevDigests map[[2]string][2]float64
	hist        []timed[map[int64]int64]
	prevOwn     *float64
	prevUser    *float64
}

// New returns a sampler that connects with dial, reads time from clock (seconds) and host signals under procRoot.
func New(dial Dialer, clock func() float64, procRoot string) *Sampler {
	s := &Sampler{dial: dial, clock: clock, host: host.NewReader(procRoot), backoff: backoffFirstS, mode: ModeNormal}
	s.resetState()
	return s
}

func (s *Sampler) resetState() {
	s.lastRun = make(map[string]float64)
	s.prevStatus = nil
	s.prevDigests = nil
	s.hist = nil
	s.prevOwn, s.prevUser = nil, nil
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

// ThreadID returns the sampler's Performance Schema thread while connected.
func (s *Sampler) ThreadID() (int64, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.threadID, s.conn != nil
}

// OwnDBSeconds is the statement time of all the sampler's connections so far; it never decreases.
func (s *Sampler) OwnDBSeconds() float64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.own
}

// UserDBSeconds is the last good statement time of the whole PMM user; it drops after a server reset.
func (s *Sampler) UserDBSeconds() float64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.userS
}

// UserEpoch increases each time the user-wide statement time went backwards.
func (s *Sampler) UserEpoch() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.userEpoch
}

// Close closes the connection.
func (s *Sampler) Close() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.drop()
}

// FreeConnections returns connections the PMM user may still open; 0 when it cannot be read.
func (s *Sampler) FreeConnections(ctx context.Context) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.conn == nil || s.limit == nil {
		return 0
	}
	used, err := s.inUse(ctx)
	if err != nil {
		return 0
	}
	return max(0, *s.limit-used)
}

func lost(err error) bool {
	var me *mysql.MySQLError
	if errors.As(err, &me) {
		return slices.Contains(lostCodes, me.Number)
	}
	var ne net.Error
	return errors.Is(err, mysql.ErrInvalidConn) || errors.Is(err, io.EOF) || errors.As(err, &ne) ||
		errors.Is(err, errNotConnected) || errors.Is(err, sql.ErrConnDone) || errors.Is(err, driver.ErrBadConn)
}

var errNotConnected = errors.New("not connected")

func (s *Sampler) drop() {
	conn := s.conn
	s.conn, s.threadID = nil, 0
	s.resetState()
	if conn != nil {
		_ = conn.Close()
	}
}

func (s *Sampler) q(ctx context.Context, label string, args ...any) ([]Row, error) {
	if s.conn == nil {
		return nil, errNotConnected
	}
	rows, err := s.conn.Query(ctx, queries[label], args...)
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
	err := s.connect(ctx)
	if err != nil {
		s.drop()
		s.nextConnect = now + s.backoff
		s.backoff = min(s.backoff*2, backoffMaxS)
		return false
	}
	s.backoff = backoffFirstS
	s.resetState()
	return true
}

func (s *Sampler) connect(ctx context.Context) error {
	conn, err := s.dial(ctx)
	if err != nil {
		return err
	}
	s.conn = conn
	rows, err := s.q(ctx, "thread_id")
	if err != nil || len(rows) == 0 {
		return fmt.Errorf("cannot read the sampler's thread: %w", err)
	}
	s.threadID = atoi(rows[0]["id"])
	if s.limit != nil {
		return nil
	}
	rows, err = s.q(ctx, "limit")
	if err != nil || len(rows) == 0 {
		return fmt.Errorf("cannot read the connection limit: %w", err)
	}
	lim, maxc := int(atoi(rows[0]["lim"])), int(atoi(rows[0]["maxc"]))
	s.unlimited, s.maxConns = lim == 0, maxc
	if lim == 0 {
		lim = maxc
	}
	s.limit = &lim
	return nil
}

func (s *Sampler) inUse(ctx context.Context) (int, error) {
	label := "in_use"
	if s.unlimited {
		label = "threads_connected"
	}
	rows, err := s.q(ctx, label)
	if err != nil {
		return 0, err
	}
	if len(rows) == 0 {
		return 0, errors.New("no connection count")
	}
	return int(atoi(rows[0]["n"])), nil
}

func (s *Sampler) due(name string, period, now float64) bool {
	if s.mode == ModeSlow {
		period = slowS
	}
	last, ok := s.lastRun[name]
	return !ok || now-last >= period-groupSlackS
}

// Sample runs one tick at now (seconds); false when not due (late ticks are skipped) or MySQL is unreachable.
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
	t0 := s.clock()
	out := &frame{Time: now, MaxConnections: s.maxConns}
	steps := []step{
		{"global_status", normalS, s.readStatus},
		{"sessions", normalS, s.readSessions},
		{"histogram", every5S, s.readHistogram},
		{"digests", every5S, s.readDigests},
		{"db_time", every5S, s.readDBTime},
		{"host", every5S, s.readHost},
		{"headroom", every5S, s.readHeadroom},
		{"replication", every10S, s.readReplication},
	}
	for _, st := range steps {
		if !s.due(st.name, st.period, now) {
			continue
		}
		s.lastRun[st.name] = now
		s.attempt(ctx, st.name, st.read, now, out)
		if st.name == "global_status" && out.db.Status["Innodb_row_lock_current_waits"] > 0 {
			s.attempt(ctx, "lock_pairs", s.readLocks, now, out)
			if len(out.db.LockPairs) > 0 && s.due("blockers", every5S, now) {
				s.lastRun["blockers"] = now
				s.attempt(ctx, "blockers", s.readBlockers, now, out)
			}
		}
	}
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
	case s.free == nil && s.conn != nil:
		reason = "headroom unreadable"
	case s.free != nil && *s.free <= minFreeConns:
		reason = "low headroom"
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
	used := delta(base.v, s.own)
	return used != nil && *used/(now-base.t) > ownLimit
}

func (s *Sampler) readStatus(ctx context.Context, now float64, out *frame) error {
	rows, err := s.q(ctx, "global_status")
	if err != nil {
		return err
	}
	status := make(map[string]float64, len(rows))
	for _, r := range rows {
		status[r["name"]] = atof(r["val"])
	}
	prev := s.prevStatus
	s.prevStatus = &timed[map[string]float64]{t: now, v: status}
	rates := make(map[string]*float64)
	for _, name := range Counters {
		cur, ok := status[name]
		if !ok {
			continue
		}
		rates[name] = nil
		if prev != nil {
			p, ok := prev.v[name]
			if ok {
				rates[name] = rate(p, cur, now-prev.t)
			}
		}
	}
	out.db.Status, out.db.Rates = status, rates
	return nil
}

func (s *Sampler) readHost(_ context.Context, now float64, out *frame) error {
	h, err := s.host.Read(now)
	out.Host = h
	return err
}

func (s *Sampler) readLocks(ctx context.Context, _ float64, out *frame) error {
	rows, err := s.q(ctx, "data_lock_waits")
	if err != nil {
		return err
	}
	pairs := make([]LockPair, 0, len(rows))
	for _, r := range rows {
		pairs = append(pairs, LockPair{
			Waiting: atoi(r["waiting"]), Blocking: atoi(r["blocking"]),
			WaitingTrx: atoi(r["waiting_trx"]), BlockingTrx: atoi(r["blocking_trx"]),
		})
	}
	out.db.LockPairs = pairs
	return nil
}

// readBlockers reads the last statement of each blocking thread's open transaction and the transaction's age:
// the newest one that takes row locks, else the newest. Without transaction events the thread's recent statements
// are used. Control statements (BEGIN, SET, ...) are skipped.
func (s *Sampler) readBlockers(ctx context.Context, _ float64, out *frame) error {
	byThread := make(map[int64]*Blocker)
	var order []int64
	get := func(thread int64) *Blocker {
		b, ok := byThread[thread]
		if !ok {
			b = &Blocker{ThreadID: thread}
			byThread[thread] = b
			order = append(order, thread)
		}
		return b
	}
	histRows, histErr := s.q(ctx, "blocker_history")
	trx := make(map[int64]string)
	for _, r := range histRows {
		thread := atoi(r["thread"])
		get(thread)
		if r["trx_event"] != "" {
			trx[thread] = r["trx_event"]
		}
	}
	locking := make(map[int64]bool)
	for _, r := range histRows { // newest first within a thread
		b := get(atoi(r["thread"]))
		open, known := trx[b.ThreadID]
		text := r["digest_text"]
		if locking[b.ThreadID] || control(text) || (known && r["nesting"] != open) {
			continue
		}
		if b.Digest == "" || takesLocks(text) {
			b.Digest, b.DigestText = r["digest"], text
			locking[b.ThreadID] = takesLocks(text)
		}
	}
	var ageErr error
	if s.conn != nil {
		var ageRows []Row
		ageRows, ageErr = s.q(ctx, "blocker_age")
		for _, r := range ageRows {
			age, err := strconv.ParseInt(r["age"], 10, 64)
			if err == nil {
				get(atoi(r["thread"])).TrxAgeS = &age
			}
		}
	}
	out.db.Blockers = make([]Blocker, 0, len(order))
	for _, thread := range order[:min(len(order), maxBlockers)] {
		out.db.Blockers = append(out.db.Blockers, *byThread[thread])
	}
	return errors.Join(histErr, ageErr)
}

func (s *Sampler) readSessions(ctx context.Context, _ float64, out *frame) error {
	rows, err := s.q(ctx, "sessions")
	if err != nil {
		return err
	}
	sessions := make([]Session, 0, len(rows))
	for _, r := range rows {
		sessions = append(sessions, Session{
			ID: atoi(r["id"]), ThreadID: atoi(r["thread"]), User: r["user"], Host: r["host"], Command: r["command"], State: r["state"],
			TimeS: atoi(r["time"]), Digest: r["digest"], DigestText: r["digest_text"],
		})
	}
	out.db.Sessions = sessions
	return nil
}

func (s *Sampler) readHistogram(ctx context.Context, now float64, out *frame) error {
	rows, err := s.q(ctx, "histogram")
	if err != nil {
		return err
	}
	snap := make(map[int64]int64)
	for _, r := range rows {
		snap[atoi(r["hi"])/1_000_000] += atoi(r["n"])
	}
	for len(s.hist) > 0 && now-s.hist[0].t > histogramWindowS+groupSlackS {
		s.hist = s.hist[1:]
	}
	var base map[int64]int64
	if len(s.hist) > 0 {
		base = s.hist[0].v
	}
	s.hist = append(s.hist, timed[map[int64]int64]{t: now, v: snap})
	if base == nil {
		return nil
	}
	out.db.P50, out.db.P99 = histogramQuantile(medianQuantile, base, snap), histogramQuantile(p99Quantile, base, snap)
	return nil
}

func (s *Sampler) readDigests(ctx context.Context, _ float64, out *frame) error {
	rows, err := s.q(ctx, "digests")
	if err != nil {
		return err
	}
	prev := s.prevDigests
	cur := make(map[[2]string][2]float64, len(rows))
	digests := make([]Digest, 0, len(rows))
	rows = slices.DeleteFunc(rows, func(r Row) bool { return internal(r["db"], r["text"]) })
	for _, r := range rows {
		key := [2]string{r["db"], r["digest"]}
		cur[key] = [2]float64{atof(r["n"]), atof(r["ps"]) / pico}
	}
	s.prevDigests = cur
	for _, r := range rows {
		key := [2]string{r["db"], r["digest"]}
		d := Digest{Schema: r["db"], Digest: r["digest"], Text: r["text"]}
		old, ok := prev[key]
		if ok {
			c, sec := delta(old[0], cur[key][0]), delta(old[1], cur[key][1])
			if c != nil && sec != nil {
				n := int64(*c)
				d.CountDelta, d.SecondsDelta = &n, sec
			}
		}
		digests = append(digests, d)
	}
	out.db.Digests = digests
	return nil
}

func (s *Sampler) readDBTime(ctx context.Context, now float64, out *frame) error {
	rows, err := s.q(ctx, "own_time", s.threadID)
	if err != nil {
		return err
	}
	ownS := atof(first(rows, "ps")) / pico
	rows, err = s.q(ctx, "user_time")
	if err != nil {
		return err
	}
	userS := atof(first(rows, "ps")) / pico
	if s.prevOwn != nil {
		out.OwnDBDelta = delta(*s.prevOwn, ownS)
	}
	if s.prevUser != nil {
		out.UserDBDelta = delta(*s.prevUser, userS)
	}
	base := 0.0
	if s.prevOwn != nil && ownS >= *s.prevOwn {
		base = *s.prevOwn
	}
	s.own += ownS - base
	if userS < s.userS {
		s.userEpoch++
	}
	s.prevOwn, s.prevUser, s.userS = &ownS, &userS, userS
	s.ownWindow = append(s.ownWindow, timed[float64]{t: now, v: s.own})
	return nil
}

func (s *Sampler) readHeadroom(ctx context.Context, _ float64, out *frame) error {
	s.free = nil
	used, err := s.inUse(ctx)
	if err != nil {
		return err
	}
	free := max(0, *s.limit-used)
	s.free = &free
	out.FreeConnections = &free
	return nil
}

func (s *Sampler) readReplication(ctx context.Context, _ float64, out *frame) error {
	rows, err := s.q(ctx, "replication")
	if err != nil {
		return err
	}
	if len(rows) == 0 {
		return nil
	}
	r := rows[0]
	rep := &Replication{IORunning: r["Replica_IO_Running"], SQLRunning: r["Replica_SQL_Running"]}
	lag, ok := r["Seconds_Behind_Source"]
	if ok {
		v := atof(lag)
		rep.LagSeconds = &v
	}
	out.db.Replication = rep
	return nil
}

func first(rows []Row, col string) string {
	if len(rows) == 0 {
		return ""
	}
	return rows[0][col]
}

func atoi(s string) int64 {
	v, _ := strconv.ParseInt(s, 10, 64)
	return v
}

func atof(s string) float64 {
	v, _ := strconv.ParseFloat(s, 64)
	return v
}

func rate(prev, cur, dt float64) *float64 {
	if dt <= 0 || cur < prev {
		return nil
	}
	v := (cur - prev) / dt
	return &v
}

func delta(prev, cur float64) *float64 {
	if cur < prev {
		return nil
	}
	v := cur - prev
	return &v
}

// histogramQuantile returns the q-quantile in seconds of queries between two snapshots keyed by upper bound in µs.
func histogramQuantile(q float64, before, after map[int64]int64) *float64 {
	for k, v := range before {
		_, ok := after[k]
		if v != 0 && !ok {
			return nil
		}
	}
	deltas := make(map[int64]int64, len(after))
	var total int64
	for k, v := range after {
		d := v - before[k]
		if d < 0 {
			return nil
		}
		deltas[k] = d
		total += d
	}
	if total == 0 {
		return nil
	}
	keys := make([]int64, 0, len(deltas))
	for k := range deltas {
		keys = append(keys, k)
	}
	sort.Slice(keys, func(i, j int) bool { return keys[i] < keys[j] })
	target, seen := q*float64(total), 0.0
	for _, k := range keys {
		seen += float64(deltas[k])
		if seen >= target {
			v := float64(k) / 1e6
			return &v
		}
	}
	return nil
}

// Estimated bytes of a status entry or blocker and of a lock pair, and the quantiles of the P50 and P99 readings.
const (
	entryBytes     = 48
	medianQuantile = 0.5
	p99Quantile    = 0.99
	lockPairBytes  = 32
)
