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

package atc

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	dto "github.com/prometheus/client_model/go"
	"github.com/sirupsen/logrus"
	"github.com/sirupsen/logrus/hooks/test"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/burst"
	"github.com/percona/pmm/agent/agents/atc/engine"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/metrics"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
	"github.com/percona/pmm/agent/agents/supervisor"
	"github.com/percona/pmm/agent/config"
)

type fakeInputs struct {
	ch       chan supervisor.ATCInputs
	mu       sync.Mutex
	next     uint16
	reserved []uint16
	released []uint16
}

func newInputs() *fakeInputs {
	return &fakeInputs{ch: make(chan supervisor.ATCInputs, 1), next: 50000}
}

func (f *fakeInputs) ATCInputs() <-chan supervisor.ATCInputs { return f.ch }

func (f *fakeInputs) ReservePort() (uint16, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.next++
	f.reserved = append(f.reserved, f.next)
	return f.next, nil
}

func (f *fakeInputs) ReleasePort(p uint16) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.released = append(f.released, p)
	return nil
}

func (f *fakeInputs) reservedCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.reserved)
}

func my(s *sample.Sample) *sampler.Status {
	st := sampler.Of(*s)
	if st == nil {
		st = &sampler.Status{}
		s.DB = st
	}
	return st
}

// pattern returns the sample a fake service sees at unix second t.
type pattern func(t float64) sample.Sample

func calm(t float64) sample.Sample {
	return sample.Sample{
		Time: t,
		Mode: sampler.ModeNormal,
		DB: &sampler.Status{
			Status: map[string]float64{"Threads_running": 2, "Threads_connected": 20, "Innodb_row_lock_current_waits": 0},
			Rates:  map[string]*float64{"Questions": new(500.0)},
		},
		MaxConnections:  151,
		FreeConnections: new(10),
	}
}

// locks is calm before from and after to, and a lock pile-up between.
func locks(from, to float64) pattern {
	return func(t float64) sample.Sample {
		s := calm(t)
		if t >= from && t < to {
			my(&s).Status["Threads_running"] = 30
			my(&s).Status["Innodb_row_lock_current_waits"] = 40
			my(&s).LockPairs = []sampler.LockPair{{Waiting: 2, Blocking: 1}}
		}
		return s
	}
}

type fakeSource struct {
	p           atomic.Pointer[pattern]
	panics      atomic.Bool
	closePanics atomic.Bool
	missing     atomic.Bool
	down        atomic.Bool
	calls       atomic.Int64
	closed      atomic.Bool
}

func newSource(p pattern) *fakeSource {
	s := &fakeSource{}
	s.p.Store(&p)
	return s
}

func (s *fakeSource) Sample(_ context.Context, now float64) (sample.Sample, bool) {
	s.calls.Add(1)
	if s.panics.Load() {
		panic("injected")
	}
	if s.missing.Load() || s.down.Load() {
		return sample.Sample{}, false
	}
	return (*s.p.Load())(now), true
}

func (s *fakeSource) FreeConnections(context.Context) int {
	if s.down.Load() {
		return 0
	}
	return 10
}

func (s *fakeSource) OwnDBSeconds() float64 { return 0.5 }

func (s *fakeSource) Close() {
	s.closed.Store(true)
	if s.closePanics.Load() {
		panic("injected in close")
	}
}

type fakeBurst struct {
	mu      sync.Mutex
	configs []string
	stopped bool
	dead    atomic.Bool
	rss     atomic.Int64
	rssErr  atomic.Bool
}

func (b *fakeBurst) Apply(cfg string) error {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.configs = append(b.configs, cfg)
	return nil
}

func (b *fakeBurst) last() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	if len(b.configs) == 0 {
		return ""
	}
	return b.configs[len(b.configs)-1]
}

func (b *fakeBurst) applied() int {
	b.mu.Lock()
	defer b.mu.Unlock()
	return len(b.configs)
}

func (b *fakeBurst) Scrapes() ([]burst.ScrapeState, error) { return nil, nil }

func (b *fakeBurst) RSS() (int64, error) {
	if b.rssErr.Load() || b.dead.Load() {
		return 0, errors.New("no such process")
	}
	rss := b.rss.Load()
	if rss == 0 {
		rss = 20 << 20
	}
	return rss, nil
}

func (b *fakeBurst) Running() bool { return !b.dead.Load() }

func (b *fakeBurst) isStopped() bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.stopped
}

func (b *fakeBurst) Stop() error {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.stopped = true
	return nil
}

func (b *fakeBurst) restart() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.stopped = false
}

type harness struct {
	t       *testing.T
	cfg     *config.Config
	in      *fakeInputs
	vm      *fakeBurst
	vmStart atomic.Int64
	mgr     atomic.Pointer[manager]
	mu      sync.Mutex
	sources map[string]*fakeSource
	pattern pattern
	d       deps
	hook    *test.Hook
	l       *logrus.Entry
}

func newHarness(t *testing.T, mode string) *harness {
	t.Helper()
	logger, hook := test.NewNullLogger()
	h := &harness{
		t:       t,
		cfg:     &config.Config{ATC: config.ATC{Mode: mode}, Paths: config.Paths{ATCDataDir: t.TempDir() + "/atc", VMAgent: "vmagent"}, Server: config.Server{Address: "pmm:8443", Username: "u", Password: "p"}},
		in:      newInputs(),
		vm:      &fakeBurst{},
		sources: make(map[string]*fakeSource),
		pattern: calm,
		hook:    hook,
		l:       logrus.NewEntry(logger),
	}
	start := time.Unix(1_800_000_000, 0)
	began := time.Now()
	h.d = deps{
		engines: []engine.Engine{testEngine{Engine: mysql.New(), h: h}},
		startBurst: func(context.Context, burst.Params) (burstRunner, error) {
			h.vmStart.Add(1)
			h.vm.restart()
			return h.vm, nil
		},
		serveMetrics: func(ctx context.Context, _ *metrics.Metrics, _ uint16) error {
			<-ctx.Done()
			return nil
		},
		clock:    func() time.Time { return start.Add(time.Since(began) * 100) },
		tick:     10 * time.Millisecond,
		cpuShare: func() float64 { return 0.001 },
	}
	h.d.onManager = func(m *manager) { h.mgr.Store(m) }
	return h
}

// testEngine is the MySQL engine with one target per service name in the scrape config and fake sources.
type testEngine struct {
	engine.Engine

	h *harness
}

func (testEngine) Targets(text string) ([]scrape.Target, error) {
	var out []scrape.Target
	for name := range strings.FieldsSeq(text) {
		out = append(out, scrape.Target{
			AgentID: "agent-" + name, ServiceName: name, Address: "127.0.0.1:42002",
			Scheme: "http", MetricsPath: "/metrics", Username: "pmm", Password: "x", Labels: map[string]string{"service_name": name},
		})
	}
	return out, nil
}

func (e testEngine) NewSource(cred string, _ *logrus.Entry) (engine.Source, error) {
	e.h.mu.Lock()
	defer e.h.mu.Unlock()
	s := newSource(e.h.pattern)
	e.h.sources[cred] = s
	return s, nil
}

// burstJobFor is the burst job the service code builds for target and kind under eng.
func burstJobFor(t *testing.T, eng engine.Engine, target scrape.Target, kind scrape.Kind) *scrape.Job {
	t.Helper()
	collectors, intervalS, ok := eng.Burst(kind)
	require.True(t, ok)
	return &scrape.Job{Target: target, Kind: kind, Collectors: collectors, IntervalS: intervalS, Allowed: allowedCollectors(eng)}
}

func (h *harness) source(name string) *fakeSource {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.sources["cnf-"+name]
}

func (h *harness) inputs(names ...string) supervisor.ATCInputs {
	cnf := make(map[string]string)
	for _, n := range names {
		cnf["agent-"+n] = "cnf-" + n
	}
	return supervisor.ATCInputs{ScrapeConfig: strings.Join(names, " "), Standalone: true, MyCnf: cnf}
}

func (h *harness) send(in supervisor.ATCInputs) {
	select {
	case <-h.in.ch:
	default:
	}
	h.in.ch <- in
}

func (h *harness) run() (context.CancelFunc, chan struct{}) {
	ctx, cancel := context.WithCancel(h.t.Context())
	done := make(chan struct{})
	go func() {
		defer close(done)
		run(ctx, h.cfg, h.in, h.l, h.d)
	}()
	h.t.Cleanup(func() {
		cancel()
		<-done
	})
	return cancel, done
}

func (h *harness) logged(part string) int {
	n := 0
	for _, e := range h.hook.AllEntries() {
		if strings.Contains(e.Message, part) {
			n++
		}
	}
	return n
}

func eventually(t *testing.T, what string, cond func() bool) {
	t.Helper()
	require.Eventually(t, cond, 3*time.Second, 5*time.Millisecond, what)
}

func names(n int) []string {
	out := make([]string, n)
	for i := range out {
		out[i] = fmt.Sprintf("db%d", i+1)
	}
	return out
}

func (f *fakeInputs) releasedCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.released)
}

// gathered returns the series of one metric family that c exports now.
func gathered(t *testing.T, c prometheus.Collector, name string) []*dto.Metric {
	t.Helper()
	reg := prometheus.NewRegistry()
	require.NoError(t, reg.Register(c))
	mfs, err := reg.Gather()
	require.NoError(t, err)
	for _, mf := range mfs {
		if mf.GetName() == name {
			return mf.GetMetric()
		}
	}
	return nil
}

func label(m *dto.Metric, name string) string {
	for _, l := range m.GetLabel() {
		if l.GetName() == name {
			return l.GetValue()
		}
	}
	return ""
}
