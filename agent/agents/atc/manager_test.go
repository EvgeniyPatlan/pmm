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
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/sirupsen/logrus"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/engine"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql"
	"github.com/percona/pmm/agent/agents/atc/engine/postgresql"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
	"github.com/percona/pmm/agent/agents/supervisor"
	"github.com/percona/pmm/agent/config"
)

func TestOffStartsNothing(t *testing.T) {
	h := newHarness(t, config.ATCModeOff)
	_, done := h.run()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("Run did not return in off mode")
	}
	assert.Zero(t, h.in.reservedCount())
	assert.NoDirExists(t, h.cfg.Paths.ATCDataDir)
	assert.Zero(t, h.vmStart.Load())
}

func TestStaysOffWhenNotStandalone(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	h.run()
	in := h.inputs("db1")
	in.Standalone, in.ExtraVMEnv = false, []string{"VMAGENT_remoteWrite_url"}
	h.send(in)
	eventually(t, "reason logged", func() bool { return h.logged("VMAGENT_remoteWrite_url") == 1 })
	h.send(in)
	time.Sleep(100 * time.Millisecond)
	assert.Equal(t, 1, h.logged("VMAGENT_remoteWrite_url"), "logged once")
	assert.Zero(t, h.vmStart.Load())
	assert.Zero(t, h.in.reservedCount())
	assert.Nil(t, h.source("db1"))

	in.ExtraVMEnv = nil
	h.send(in)
	eventually(t, "custom write url logged", func() bool { return h.logged("remote-write") == 1 })
}

func TestDataDirNotWritable(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	require.NoError(t, os.MkdirAll(h.cfg.Paths.ATCDataDir, 0o500))
	t.Cleanup(func() { _ = os.Chmod(h.cfg.Paths.ATCDataDir, 0o700) })
	_, done := h.run()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("Run did not return")
	}
	assert.Equal(t, 1, h.logged("not writable"))
	assert.Zero(t, h.in.reservedCount())
}

func TestTargetVanishesMidBurst(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	h.pattern = locks(1_800_000_020, 1e12)
	h.run()
	h.send(h.inputs("db1", "db2"))
	eventually(t, "burst for db1 or db2", func() bool { return strings.Contains(h.vm.last(), "job_name: atc_burst") })
	burstFor := "db1"
	if !strings.Contains(h.vm.last(), "service_name: db1") {
		burstFor = "db2"
	}
	other := map[string]string{"db1": "db2", "db2": "db1"}[burstFor]
	src := h.source(burstFor)
	h.send(h.inputs(other))
	eventually(t, "burst job gone", func() bool { return !strings.Contains(h.vm.last(), "service_name: "+burstFor) })
	eventually(t, "service stopped", src.closed.Load)
	calls := src.calls.Load()
	time.Sleep(50 * time.Millisecond)
	assert.Equal(t, calls, src.calls.Load(), "no more samples")
}

func TestKillSwitch(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	h.pattern = locks(1_800_000_020, 1e12)
	h.run()
	h.send(h.inputs("db1"))
	eventually(t, "burst", func() bool { return strings.Contains(h.vm.last(), "job_name: atc_burst") })
	off := filepath.Join(h.cfg.Paths.ATCDataDir, "disable")
	require.NoError(t, os.WriteFile(off, nil, 0o600))
	src := h.source("db1")
	eventually(t, "stopped", func() bool { return src.closed.Load() && !strings.Contains(h.vm.last(), "job_name: atc_burst") })
	require.NoError(t, os.Remove(off))
	eventually(t, "resumed", func() bool { s := h.source("db1"); return s != src && s.calls.Load() > 0 })
}

func TestPanicDisablesUntilRestart(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	_, done := h.run()
	h.send(h.inputs("db1"))
	eventually(t, "sampling", func() bool { s := h.source("db1"); return s != nil && s.calls.Load() > 2 })
	h.source("db1").panics.Store(true)
	eventually(t, "fault logged", func() bool { return h.logged("disabled until") == 1 })
	h.send(h.inputs("db1", "db2"))
	time.Sleep(100 * time.Millisecond)
	assert.Nil(t, h.source("db2"), "no new services after a fault")
	select {
	case <-done:
		t.Fatal("Run returned after a fault")
	default:
	}
	m := h.mgr.Load()
	require.NotNil(t, m)
	assert.True(t, guardActive(t, m.metrics, "fault"))
}

func guardActive(t *testing.T, c prometheus.Collector, name string) bool {
	t.Helper()
	reg := prometheus.NewRegistry()
	require.NoError(t, reg.Register(c))
	mfs, err := reg.Gather()
	require.NoError(t, err)
	for _, mf := range mfs {
		if mf.GetName() != "atc_guard_active" {
			continue
		}
		for _, m := range mf.GetMetric() {
			for _, l := range m.GetLabel() {
				if l.GetName() == "guard" && l.GetValue() == name && m.GetGauge().GetValue() == 1 {
					return true
				}
			}
		}
	}
	return false
}

func TestNinthServiceRefused(t *testing.T) {
	h := newHarness(t, config.ATCModeRecord)
	h.run()
	h.send(h.inputs(names(9)...))
	eventually(t, "eight sampled", func() bool { return h.source("db8") != nil })
	time.Sleep(50 * time.Millisecond)
	assert.Nil(t, h.source("db9"))
	assert.Equal(t, 1, h.logged("8 services"))
	assert.Zero(t, h.vmStart.Load(), "record mode runs no vmagent")
}

func TestKillSwitchStopsHost(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	h.run()
	h.send(h.inputs("db1"))
	eventually(t, "vmagent", func() bool { return h.vmStart.Load() == 1 && h.in.reservedCount() == 1 })
	off := filepath.Join(h.cfg.Paths.ATCDataDir, "disable")
	require.NoError(t, os.WriteFile(off, nil, 0o600))
	eventually(t, "host stopped", func() bool { return h.vm.isStopped() && h.in.releasedCount() == 1 })
	require.NoError(t, os.Remove(off))
	eventually(t, "host back", func() bool { return h.vmStart.Load() == 2 && !h.vm.isStopped() })
}

func TestKillSwitchAtStartup(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	require.NoError(t, os.MkdirAll(h.cfg.Paths.ATCDataDir, 0o700))
	require.NoError(t, os.WriteFile(filepath.Join(h.cfg.Paths.ATCDataDir, "disable"), nil, 0o600))
	h.send(h.inputs("db1"))
	h.run()
	time.Sleep(100 * time.Millisecond)
	assert.Zero(t, h.vmStart.Load())
	assert.Nil(t, h.source("db1"))
}

func TestDeadVmagentIsRestarted(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	h.run()
	h.send(h.inputs("db1"))
	eventually(t, "vmagent", func() bool { return h.vmStart.Load() == 1 })
	h.vm.dead.Store(true)
	eventually(t, "restarted", func() bool { return h.vmStart.Load() >= 2 })
	assert.Positive(t, h.logged("vmagent stopped running"))
}

func TestOversizedVmagentIsRestarted(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	h.run()
	h.send(h.inputs("db1"))
	eventually(t, "vmagent", func() bool { return h.vmStart.Load() == 1 })
	h.vm.rss.Store(200 << 20)
	eventually(t, "restarted", func() bool { return h.vmStart.Load() >= 2 })
	eventually(t, "memory guard", func() bool { return guardActive(t, h.mgr.Load().metrics, "memory") })
}

func TestRemovedServiceSeriesDropped(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	h.run()
	h.send(h.inputs("db1", "db2"))
	eventually(t, "both", func() bool { s := h.source("db2"); return s != nil && s.calls.Load() > 2 })
	m := h.mgr.Load()
	h.send(h.inputs("db1"))
	eventually(t, "db2 gone", func() bool {
		for _, x := range gathered(t, m.metrics, "atc_mode") {
			if label(x, "service_name") == "db2" {
				return false
			}
		}
		return true
	})
}

func TestPanicInCleanupDoesNotCrash(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	h.run()
	h.send(h.inputs("db1"))
	eventually(t, "sampling", func() bool { s := h.source("db1"); return s != nil && s.calls.Load() > 2 })
	src := h.source("db1")
	src.closePanics.Store(true)
	src.panics.Store(true)
	eventually(t, "fault logged", func() bool { return h.logged("disabled until") >= 1 && src.closed.Load() })
}

func TestChangedMyCnfEndsOpenIncident(t *testing.T) {
	h := newHarness(t, config.ATCModeRules)
	h.pattern = locks(1_800_000_020, 1e12)
	h.run()
	h.send(h.inputs("db1"))
	eventually(t, "burst for db1", func() bool { return strings.Contains(h.vm.last(), "job_name: atc_burst") })
	m := h.mgr.Load()
	infos := gathered(t, m.metrics, "atc_incident_info")
	require.Len(t, infos, 1)
	id := label(infos[0], "id")
	old := h.source("db1")
	in := h.inputs("db1")
	in.MyCnf["agent-db1"] = "cnf-db1-v2"
	h.send(in)
	eventually(t, "old service stopped", old.closed.Load)
	eventually(t, "the open incident ended", func() bool {
		for _, x := range gathered(t, m.metrics, "atc_incident_end_timestamp_seconds") {
			if label(x, "id") == id {
				return true
			}
		}
		return false
	})
}

// brokenEngine is an engine whose targets cannot be read.
type brokenEngine struct {
	engine.Engine
}

func (brokenEngine) Name() string {
	return "broken"
}

func (brokenEngine) Targets(string) ([]scrape.Target, error) {
	return nil, errors.New("scrape config is unreadable")
}

func TestFailingEngineDoesNotStopOthers(t *testing.T) {
	h := newHarness(t, config.ATCModeRecord)
	h.d.engines = []engine.Engine{brokenEngine{Engine: mysql.New()}, h.d.engines[0]}
	h.run()
	h.send(h.inputs("db1"))
	eventually(t, "db1 sampled", func() bool { return h.source("db1") != nil })
	eventually(t, "warning logged", func() bool { return h.logged("cannot read the targets") >= 1 })
	for _, e := range h.hook.AllEntries() {
		if strings.Contains(e.Message, "cannot read the targets") {
			assert.Equal(t, logrus.WarnLevel, e.Level)
			assert.Equal(t, "broken", e.Data["engine"])
		}
	}
}

func TestOnlyEngineFailingReconcilesNothing(t *testing.T) {
	h := newHarness(t, config.ATCModeRecord)
	h.d.engines = []engine.Engine{brokenEngine{Engine: mysql.New()}}
	h.run()
	h.send(h.inputs("db1"))
	eventually(t, "warning logged", func() bool { return h.logged("cannot read the targets") >= 1 })
	assert.Nil(t, h.source("db1"))
	assert.Zero(t, h.vmStart.Load())
}

// pgEngine is the PostgreSQL engine with one fixed target, pg1, whose accepted credentials get fake sources.
type pgEngine struct {
	engine.Engine

	h *harness
}

func (pgEngine) Targets(string) ([]scrape.Target, error) {
	return []scrape.Target{{
		AgentID: "agent-pg1", ServiceName: "pg1", Address: "127.0.0.1:42003",
		Scheme: "http", MetricsPath: "/metrics", Username: "pmm", Password: "x", Labels: map[string]string{"service_name": "pg1"},
	}}, nil
}

func (e pgEngine) NewSource(cred string, l *logrus.Entry) (engine.Source, error) {
	inner, err := e.Engine.NewSource(cred, l)
	if err != nil {
		return nil, err
	}
	inner.Close()
	e.h.mu.Lock()
	defer e.h.mu.Unlock()
	s := newSource(func(t float64) sample.Sample { return sample.Sample{Time: t} })
	e.h.sources[cred] = s
	return s, nil
}

func TestCredentialRefusedIsLogged(t *testing.T) {
	const password = "s3cret-pw"
	remote := "postgres://pmm:" + password + "@10.0.0.5:5432/postgres?sslmode=disable"
	h := newHarness(t, config.ATCModeRules)
	h.d.engines = []engine.Engine{h.d.engines[0], pgEngine{Engine: postgresql.New(), h: h}}
	h.run()
	in := h.inputs("db1")
	in.PostgresDSN = map[string]string{"agent-pg1": remote}
	h.send(in)
	eventually(t, "db1 sampled", func() bool { return h.source("db1") != nil && h.source("db1").calls.Load() > 0 })
	eventually(t, "refusal logged", func() bool { return h.logged("not a local host") == 1 })

	again := h.inputs("db1", "db2")
	again.PostgresDSN = in.PostgresDSN
	h.send(again)
	eventually(t, "db2 sampled", func() bool { return h.source("db2") != nil })
	settled := h.inputs("db1", "db2", "db3")
	settled.PostgresDSN = in.PostgresDSN
	h.send(settled)
	eventually(t, "the pass after db2's is reached", func() bool { return h.source("db3") != nil })
	assert.Equal(t, 1, h.logged("not a local host"), "the same credential is refused silently")

	changed := h.inputs("db1", "db2", "db3")
	otherRemote := "postgres://pmm:" + password + "@10.0.0.6:5432/postgres?sslmode=disable"
	changed.PostgresDSN = map[string]string{"agent-pg1": otherRemote}
	h.send(changed)
	eventually(t, "changed credential refused again", func() bool { return h.logged("not a local host") == 2 })

	m := h.mgr.Load()
	eventually(t, "only the MySQL services run", func() bool {
		return slices.Equal([]string{"db1", "db2", "db3"}, modeServices(t, m))
	})

	local := "postgres://pmm:" + password + "@127.0.0.1:1/postgres?sslmode=disable"
	accepted := h.inputs("db1", "db2", "db3")
	accepted.PostgresDSN = map[string]string{"agent-pg1": local}
	h.send(accepted)
	eventually(t, "pg1 runs with a local credential", func() bool {
		return slices.Equal([]string{"db1", "db2", "db3", "pg1"}, modeServices(t, m))
	})
	refusedAgain := h.inputs("db1", "db2", "db3")
	refusedAgain.PostgresDSN = changed.PostgresDSN
	h.send(refusedAgain)
	eventually(t, "a credential refused before an accepted one is logged again", func() bool { return h.logged("not a local host") == 3 })
	eventually(t, "pg1 stops", func() bool {
		h.mu.Lock()
		defer h.mu.Unlock()
		return h.sources[local].closed.Load()
	})
	for _, e := range h.hook.AllEntries() {
		text, err := e.String()
		require.NoError(t, err)
		assert.NotContains(t, text, password)
		assert.NotContains(t, text, "10.0.0.")
		if strings.Contains(e.Message, "not a local host") {
			assert.Equal(t, logrus.WarnLevel, e.Level)
			assert.Equal(t, "pg1", e.Data["service"])
		}
	}
}

func TestPostgresRunsRulesWithoutModel(t *testing.T) {
	model, err := postgresql.New().Model()
	mode, why := effectiveMode(config.ATCModeShadow, model, err)
	assert.Equal(t, config.ATCModeRules, mode)
	assert.Contains(t, why, "no PostgreSQL model in this release")

	h := newHarness(t, config.ATCModeShadow)
	h.d.engines = []engine.Engine{pgEngine{Engine: postgresql.New(), h: h}}
	h.run()
	local := "postgres://pmm@127.0.0.1:1/postgres?sslmode=disable"
	h.send(supervisor.ATCInputs{Standalone: true, PostgresDSN: map[string]string{"agent-pg1": local}})
	eventually(t, "pg1 sampled", func() bool {
		h.mu.Lock()
		defer h.mu.Unlock()
		s := h.sources[local]
		return s != nil && s.calls.Load() > 0
	})
	eventually(t, "mode fallback logged", func() bool {
		return h.logged("Capture mode shadow runs as rules: the model is unusable: no PostgreSQL model in this release") == 1
	})
	m := h.mgr.Load()
	eventually(t, "pg1 runs the rules", func() bool {
		for _, x := range gathered(t, m.metrics, "atc_mode") {
			if label(x, "service_name") == "pg1" {
				return label(x, "mode") == config.ATCModeRules
			}
		}
		return false
	})
}

// modeServices are the sorted service names with an atc_mode series.
func modeServices(t *testing.T, m *manager) []string {
	t.Helper()
	xs := gathered(t, m.metrics, "atc_mode")
	out := make([]string, 0, len(xs))
	for _, x := range xs {
		out = append(out, label(x, "service_name"))
	}
	slices.Sort(out)
	return out
}

func TestDefaultEngines(t *testing.T) {
	engines := defaultDeps().engines
	got := make([]string, 0, len(engines))
	for _, e := range engines {
		got = append(got, e.Name())
	}
	assert.Equal(t, []string{"mysql", "postgresql"}, got)
}
