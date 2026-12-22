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

package atc

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"runtime/debug"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/sirupsen/logrus"

	"github.com/percona/pmm/agent/agents/atc/burst"
	"github.com/percona/pmm/agent/agents/atc/engine"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql"
	"github.com/percona/pmm/agent/agents/atc/engine/postgresql"
	"github.com/percona/pmm/agent/agents/atc/guard"
	"github.com/percona/pmm/agent/agents/atc/metrics"
	"github.com/percona/pmm/agent/agents/atc/scrape"
	"github.com/percona/pmm/agent/agents/supervisor"
	"github.com/percona/pmm/agent/config"
)

const (
	killSwitchFile  = "disable"
	remoteWritePath = "/victoriametrics/api/v1/write"
	hostMaxRSS      = 128 << 20
	restartFirst    = 5 * time.Second
	restartMax      = 5 * time.Minute
	restartHealthy  = 10 * time.Minute
	// triggerWarmup is spec 7.5: no trigger in a service's first 30 minutes except hard limits.
	triggerWarmup = 30 * time.Minute
)

var errBackoff = errors.New("waiting before the next vmagent start")

type configGetter interface {
	Get() *config.Config
}

// Inputs are what atc takes from the supervisor.
type Inputs interface {
	ATCInputs() <-chan supervisor.ATCInputs
	ReservePort() (uint16, error)
	ReleasePort(port uint16) error
}

type burstRunner interface {
	Apply(cfg string) error
	Scrapes() ([]burst.ScrapeState, error)
	RSS() (int64, error)
	Running() bool
	Stop() error
}

type deps struct {
	engines      []engine.Engine
	startBurst   func(ctx context.Context, p burst.Params) (burstRunner, error)
	serveMetrics func(ctx context.Context, m *metrics.Metrics, port uint16) error
	clock        func() time.Time
	tick         time.Duration
	cpuShare     func() float64
	onManager    func(m *manager)
	// warmup is how long after a service's first sample only hard limits trigger; tests set 0.
	warmup time.Duration
}

func unixSeconds(t time.Time) float64 {
	return float64(t.UnixNano()) / 1e9
}

func defaultDeps() deps {
	return deps{
		engines: []engine.Engine{mysql.New(), postgresql.New()},
		startBurst: func(ctx context.Context, p burst.Params) (burstRunner, error) {
			return burst.Start(ctx, p)
		},
		serveMetrics: metrics.Serve,
		clock:        time.Now,
		tick:         time.Second,
		cpuShare:     newCPUMeter().share,
		warmup:       triggerWarmup,
	}
}

// Run captures incidents of the local services of its engines until ctx ends; a fault disables it, never the agent.
func Run(ctx context.Context, cfg configGetter, in Inputs, l *logrus.Entry) {
	run(ctx, cfg.Get(), in, l, defaultDeps())
}

func run(ctx context.Context, cfg *config.Config, in Inputs, l *logrus.Entry, d deps) {
	defer func() {
		r := recover()
		if r != nil {
			l.Errorf("Incident capture stopped after a fault: %v\n%s", r, debug.Stack())
		}
	}()
	if cfg.ATC.Mode == "" || cfg.ATC.Mode == config.ATCModeOff {
		return
	}
	err := cfg.ATC.Validate()
	if err != nil {
		l.Errorf("Incident capture is off: %s.", err)
		return
	}
	err = checkDataDir(cfg.Paths.ATCDataDir)
	if err != nil {
		l.Errorf("Incident capture is off: data directory %s is not writable: %s.", cfg.Paths.ATCDataDir, err)
		return
	}
	m := newManager(cfg, in, l, d)
	if d.onManager != nil {
		d.onManager(m)
	}
	defer m.shutdown()
	m.loop(ctx)
}

func checkDataDir(dir string) error {
	err := os.MkdirAll(dir, 0o700)
	if err != nil {
		return err
	}
	f, err := os.CreateTemp(dir, ".write-check-")
	if err != nil {
		return err
	}
	_ = f.Close()
	return os.Remove(f.Name())
}

type handle struct {
	target scrape.Target
	engine string
	cred   string
	cancel context.CancelFunc
	done   chan struct{}
}

// want is a service the latest inputs ask for: its target, its engine and the engine's credential for it.
type want struct {
	target scrape.Target
	eng    engine.Engine
	cred   string
}

type manager struct {
	cfg     *config.Config
	in      Inputs
	l       *logrus.Entry
	d       deps
	guards  *guard.Guards
	metrics *metrics.Metrics

	latest    *supervisor.ATCInputs
	services  map[string]*handle
	offReason string
	disabled  bool
	tooMany   bool
	faults    chan string
	faulted   atomic.Bool
	// refused is the credential each service's last source refused; the refusal is logged once per credential.
	refused map[string]string

	hostMu      sync.Mutex
	vm          burstRunner
	metricsPort uint16
	stopMetrics context.CancelFunc
	burstJob    *scrape.Job
	burstOwner  string
	nextStart   time.Time
	backoff     time.Duration
	vmSince     time.Time
}

func newManager(cfg *config.Config, in Inputs, l *logrus.Entry, d deps) *manager {
	models := make(map[string]string, len(d.engines))
	for _, e := range d.engines {
		models[e.Name()] = modelLabel(e)
	}
	return &manager{
		cfg: cfg, in: in, l: l, d: d,
		guards:   guard.New(d.clock),
		metrics:  metrics.New(models),
		services: make(map[string]*handle),
		refused:  make(map[string]string),
		faults:   make(chan string, 1),
	}
}

func (m *manager) loop(ctx context.Context) {
	t := time.NewTicker(m.d.tick)
	defer t.Stop()
	m.checkKillSwitch(ctx)
	for {
		select {
		case <-ctx.Done():
			return
		case in := <-m.in.ATCInputs():
			m.latest = &in
			m.checkKillSwitch(ctx)
			m.apply(ctx)
		case name := <-m.faults:
			m.onFault(name)
		case <-t.C:
			m.checkKillSwitch(ctx)
			m.superviseHost(ctx)
		}
	}
}

func notStandaloneReason(in supervisor.ATCInputs) string {
	if len(in.ExtraVMEnv) > 0 {
		return "vmagent has extra settings: " + strings.Join(in.ExtraVMEnv, ", ")
	}
	return "vmagent writes to a custom remote-write address"
}

func (m *manager) apply(ctx context.Context) {
	if m.latest == nil || m.disabled || m.faulted.Load() {
		return
	}
	in := *m.latest
	if !in.Standalone {
		reason := notStandaloneReason(in)
		if reason != m.offReason {
			m.l.Warnf("Incident capture is off: %s; it runs only with PMM's own metrics storage.", reason)
			m.offReason = reason
		}
		m.off()
		return
	}
	m.offReason = ""
	wanted, failed := m.wanted(in)
	if len(failed) == len(m.d.engines) {
		return
	}
	names := slices.Sorted(maps.Keys(wanted))
	admitted := m.guards.Admit(names)
	if len(admitted) < len(names) && !m.tooMany {
		m.l.Warnf("Incident capture watches at most 8 services per host; %d are left out.", len(names)-len(admitted))
	}
	m.tooMany = len(admitted) < len(names)
	if len(admitted) > 0 {
		err := m.ensureHost(ctx)
		if err != nil && !errors.Is(err, errBackoff) {
			m.l.Errorf("Incident capture cannot start its vmagent, bursts are off: %s.", err)
		}
	}
	m.reconcile(ctx, admitted, wanted, failed)
}

// wanted returns the services of all engines that have a credential, keyed by service name; the first engine
// to name a service keeps it, and within an engine the last target of that name wins; engines whose targets
// cannot be read are logged and returned by name so their running services stay as they are.
func (m *manager) wanted(in supervisor.ATCInputs) (map[string]want, map[string]bool) {
	out := make(map[string]want)
	failed := make(map[string]bool)
	for _, e := range m.d.engines {
		targets, err := e.Targets(in.ScrapeConfig)
		if err != nil {
			m.l.WithField("engine", e.Name()).Warnf("Incident capture cannot read the targets: %s.", err)
			failed[e.Name()] = true
			continue
		}
		for _, t := range targets {
			cred, ok := e.Credential(in, t.AgentID)
			if !ok {
				continue
			}
			prev, taken := out[t.ServiceName]
			if taken && prev.eng.Name() != e.Name() {
				m.l.WithField("service", t.ServiceName).Debugf("Incident capture keeps the service under engine %s, not %s.", prev.eng.Name(), e.Name())
				continue
			}
			out[t.ServiceName] = want{target: t, eng: e, cred: cred}
		}
	}
	return out, failed
}

func (m *manager) reconcile(ctx context.Context, admitted []string, wanted map[string]want, failed map[string]bool) {
	for name := range m.refused {
		_, ok := wanted[name]
		if !ok {
			delete(m.refused, name)
		}
	}
	for name, h := range m.services {
		if failed[h.engine] {
			continue
		}
		w, ok := wanted[name]
		kept := ok && slices.Contains(admitted, name)
		if !kept || !sameTarget(w.target, h.target) || w.eng.Name() != h.engine || w.cred != h.cred {
			m.stopService(name)
		}
		if !kept {
			m.metrics.RemoveService(name)
		}
	}
	for _, name := range admitted {
		_, running := m.services[name]
		if running {
			continue
		}
		w := wanted[name]
		l := m.l.WithField("service", name)
		src, err := w.eng.NewSource(w.cred, l)
		if err != nil {
			m.refuse(l, name, w.cred, err)
			continue
		}
		delete(m.refused, name)
		err = m.metrics.SetService(name, w.eng.Name(), w.eng.Signals(), w.target.Labels)
		if err != nil {
			l.Errorf("Incident capture skips the service: %s.", err)
			src.Close()
			continue
		}
		s, err := m.newService(w.target, w.eng, src)
		if err != nil {
			l.Errorf("Incident capture skips the service: %s.", err)
			m.metrics.RemoveService(name)
			src.Close()
			continue
		}
		sctx, cancel := context.WithCancel(ctx)
		h := &handle{target: w.target, engine: w.eng.Name(), cred: w.cred, cancel: cancel, done: make(chan struct{})}
		m.services[name] = h
		go s.run(sctx, h.done)
	}
}

// refuse logs that a service's credential was refused, once until the credential changes.
func (m *manager) refuse(l *logrus.Entry, name, cred string, err error) {
	prev, seen := m.refused[name]
	if seen && prev == cred {
		return
	}
	m.refused[name] = cred
	l.Warnf("Incident capture skips the service: %s.", err)
}

func sameTarget(a, b scrape.Target) bool {
	return a.AgentID == b.AgentID && a.Address == b.Address && a.Scheme == b.Scheme && a.MetricsPath == b.MetricsPath &&
		a.Username == b.Username && a.Password == b.Password
}

func (m *manager) stopService(name string) {
	h, ok := m.services[name]
	if !ok {
		return
	}
	h.cancel()
	<-h.done
	delete(m.services, name)
}

func (m *manager) stopServices() {
	for name := range m.services {
		m.stopService(name)
	}
}

// off stops the services, drops their series and stops the host's vmagent and metrics server.
func (m *manager) off() {
	for name := range m.services {
		m.stopService(name)
		m.metrics.RemoveService(name)
	}
	m.stopHost()
}

func (m *manager) checkKillSwitch(ctx context.Context) {
	_, err := os.Stat(filepath.Join(m.cfg.Paths.ATCDataDir, killSwitchFile))
	off := err == nil
	switch {
	case off && !m.disabled:
		m.l.Warnf("Incident capture is paused: %s exists.", filepath.Join(m.cfg.Paths.ATCDataDir, killSwitchFile))
		m.disabled = true
		m.off()
	case !off && m.disabled:
		m.l.Info("Incident capture resumes.")
		m.disabled = false
		m.apply(ctx)
	}
}

// fault is called by a service goroutine that recovered a panic.
func (m *manager) fault(name string, r any) {
	m.faulted.Store(true)
	m.guards.Fault()
	m.l.WithField("service", name).Errorf("Incident capture fault, disabled until pmm-agent restarts: %v\n%s", r, debug.Stack())
	select {
	case m.faults <- name:
	default:
	}
}

func (m *manager) onFault(string) {
	m.stopServices()
}

func (m *manager) ensureHost(ctx context.Context) error {
	if m.cfg.ATC.Mode == config.ATCModeRecord {
		return nil
	}
	m.hostMu.Lock()
	defer m.hostMu.Unlock()
	if m.vm != nil {
		return nil
	}
	now := m.d.clock()
	if now.Before(m.nextStart) {
		return errBackoff
	}
	if m.stopMetrics == nil {
		port, err := m.in.ReservePort()
		if err != nil {
			return fmt.Errorf("cannot reserve a port for metrics: %w", err)
		}
		mctx, cancel := context.WithCancel(ctx)
		m.metricsPort, m.stopMetrics = port, cancel
		go func() {
			err := m.d.serveMetrics(mctx, m.metrics, port)
			if err != nil && !errors.Is(err, context.Canceled) {
				m.l.Errorf("Incident capture metrics stopped: %s.", err)
			}
		}()
	}
	scheme := "https://"
	if m.cfg.Server.WithoutTLS {
		scheme = "http://"
	}
	vm, err := m.d.startBurst(ctx, burst.Params{
		Binary: m.cfg.Paths.VMAgent, Dir: filepath.Join(m.cfg.Paths.ATCDataDir, "vmagent"),
		RemoteWriteURL: scheme + m.cfg.Server.Address + remoteWritePath,
		Username:       m.cfg.Server.Username, Password: m.cfg.Server.Password, InsecureTLS: m.cfg.Server.InsecureTLS,
		Ports: m.in,
	})
	if err != nil {
		m.delayStart(now)
		return err
	}
	m.vm, m.vmSince = vm, now
	return m.render()
}

// delayStart pushes the next vmagent start back, doubling the wait up to restartMax; hostMu must be held.
func (m *manager) delayStart(now time.Time) {
	m.backoff = min(max(2*m.backoff, restartFirst), restartMax)
	m.nextStart = now.Add(m.backoff)
}

// superviseHost restarts a vmagent that died or grew past hostMaxRSS.
func (m *manager) superviseHost(ctx context.Context) {
	if m.disabled || m.faulted.Load() || len(m.services) == 0 || m.cfg.ATC.Mode == config.ATCModeRecord {
		return
	}
	m.hostMu.Lock()
	vm := m.vm
	why := ""
	if vm != nil {
		rss, err := vm.RSS()
		switch {
		case !vm.Running():
			why = "vmagent stopped running"
		case err != nil:
			why = "vmagent memory is unreadable: " + err.Error()
		case rss > hostMaxRSS:
			why = fmt.Sprintf("vmagent uses %d MiB", rss>>20)
			m.guards.Trip(guard.Memory)
		}
	}
	now := m.d.clock()
	if vm != nil && why == "" && now.Sub(m.vmSince) >= restartHealthy {
		m.backoff = 0
	}
	if why != "" {
		m.l.Warnf("Incident capture restarts its vmagent: %s.", why)
		_ = vm.Stop()
		m.vm, m.burstJob, m.burstOwner = nil, nil, ""
		m.delayStart(now)
	}
	m.hostMu.Unlock()
	if vm != nil && why == "" {
		return
	}
	err := m.ensureHost(ctx)
	if err != nil && !errors.Is(err, errBackoff) {
		m.l.Errorf("Incident capture cannot start its vmagent, bursts are off: %s.", err)
	}
}

// render writes the vmagent config; hostMu must be held.
func (m *manager) render() error {
	if m.vm == nil {
		return nil
	}
	text, err := scrape.RenderConfig(m.burstJob, scrape.SelfJob{Address: fmt.Sprintf("127.0.0.1:%d", m.metricsPort)})
	if err != nil {
		return err
	}
	return m.vm.Apply(text)
}

// setBurst sets or clears the host's one burst job; clearing only removes the owner's own job.
func (m *manager) setBurst(owner string, job *scrape.Job) error {
	m.hostMu.Lock()
	defer m.hostMu.Unlock()
	if job == nil && m.burstOwner != owner {
		return nil
	}
	m.burstJob, m.burstOwner = job, owner
	if job == nil {
		m.burstOwner = ""
	}
	return m.render()
}

func (m *manager) host() burstRunner {
	m.hostMu.Lock()
	defer m.hostMu.Unlock()
	return m.vm
}

// hostFor returns the vmagent and whether its burst job belongs to owner.
func (m *manager) hostFor(owner string) (burstRunner, bool) {
	m.hostMu.Lock()
	defer m.hostMu.Unlock()
	return m.vm, m.burstOwner == owner
}

func (m *manager) shutdown() {
	m.stopServices()
	m.stopHost()
}

func (m *manager) stopHost() {
	m.hostMu.Lock()
	defer m.hostMu.Unlock()
	if m.vm != nil {
		err := m.vm.Stop()
		if err != nil {
			m.l.Warnf("Incident capture vmagent did not stop cleanly: %s.", err)
		}
		m.vm = nil
	}
	m.burstJob, m.burstOwner = nil, ""
	if m.stopMetrics != nil {
		m.stopMetrics()
		_ = m.in.ReleasePort(m.metricsPort)
		m.stopMetrics = nil
	}
}

type cpuMeter struct {
	mu   sync.Mutex
	at   time.Time
	used time.Duration
}

func newCPUMeter() *cpuMeter {
	c := &cpuMeter{}
	c.at, c.used = time.Now(), cpuUsed()
	return c
}

func cpuUsed() time.Duration {
	var ru syscall.Rusage
	err := syscall.Getrusage(syscall.RUSAGE_SELF, &ru)
	if err != nil {
		return 0
	}
	return time.Duration(ru.Utime.Nano() + ru.Stime.Nano())
}

// share is the agent's CPU use since the previous call, as a share of one core.
func (c *cpuMeter) share() float64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	now, used := time.Now(), cpuUsed()
	wall := now.Sub(c.at)
	s := 0.0
	if wall > 0 {
		s = float64(used-c.used) / float64(wall)
	}
	c.at, c.used = now, used
	return s
}

// modelLabel is the version label of an engine's model, or none when the model is invalid.
func modelLabel(e engine.Engine) string {
	m, err := e.Model()
	if err != nil {
		return "none"
	}
	return m.Version
}
