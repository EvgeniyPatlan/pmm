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

package detect

import (
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

// load is one second of MySQL as the sampler sees it; p99 (seconds) is reported only every 5 s, like the sampler,
// alternating with p99Alt when that is set.
type load struct {
	running, connected, waits                  float64
	questions, rowsRead, selectScan, poolReads float64
	p99, p99Alt                                float64
	maxConns                                   int
}

func (l load) sample(t float64) sample.Sample {
	rate := func(v float64) *float64 { return &v }
	s := sample.Sample{
		Time: t, Mode: sampler.ModeNormal, MaxConnections: l.maxConns,
		DB: &sampler.Status{
			Status: map[string]float64{
				"Threads_running": l.running, "Threads_connected": l.connected, "Innodb_row_lock_current_waits": l.waits,
			},
			Rates: map[string]*float64{
				"Questions": rate(l.questions), "Innodb_rows_read": rate(l.rowsRead), "Select_scan": rate(l.selectScan),
				"Innodb_buffer_pool_reads": rate(l.poolReads), "Innodb_row_lock_waits": rate(0), "Innodb_row_lock_time": rate(0),
				"Aborted_connects": rate(0),
			},
		},
	}
	switch {
	case int(t)%5 != 0:
	case l.p99Alt > 0 && int(t)%10 == 5:
		my(&s).P99 = &l.p99Alt
	default:
		my(&s).P99 = &l.p99
	}
	return s
}

// The 2026-12-11 lab demo: idle MySQL, then sysbench at ~200 tps with 32 threads.
var (
	idle  = load{running: 1, connected: 2, questions: 6.6, rowsRead: 0.06, selectScan: 0.1, p99: 0.0003, maxConns: 151}
	bench = load{running: 4, connected: 35, questions: 3600, rowsRead: 82000, selectScan: 0.1, poolReads: 36, p99: 0.015, maxConns: 151}
)

// pipeline wires detection the way service.step does.
type pipeline struct {
	carry   *Carry
	normals *Normals
	feats   *Features
	rules   *Rules
	t       float64
}

func newPipeline() *pipeline {
	return &pipeline{carry: &Carry{}, normals: NewNormals(len(Signals)), feats: NewFeatures(len(Signals)), rules: NewRules(Round3Rules), t: 1_800_000_000}
}

type outcome struct {
	fired  bool
	at     float64
	kind   scrape.Kind
	ratios [len(Signals)]float64
}

// feed runs n seconds of load; running cycles through the given Threads_running values when set.
func (p *pipeline) feed(n int, l load, running ...float64) outcome {
	var out outcome
	for i := range n {
		if len(running) > 0 {
			l.running = running[i%len(running)]
		}
		s := l.sample(p.t)
		values := p.carry.Values(s)
		ratios := [len(Signals)]float64(p.normals.Ratios(s.Time, values[:]))
		x := p.feats.Row(s.Time, ratios[:], false, captureStateCapS)
		fire, _ := p.rules.Decide(x, values, s)
		out.ratios = ratios
		if fire && !out.fired {
			out.fired, out.at, out.kind = true, float64(i), TypeOf(s, ratios, DiskWrite{})
		}
		p.t++
	}
	return out
}

func TestLoadFromIdleIsNotAnIncident(t *testing.T) {
	p := newPipeline()
	require.False(t, p.feed(900, idle).fired)
	got := p.feed(300, bench, 3, 5, 8, 4, 6, 9, 2, 7)
	assert.InDelta(t, 11.7, got.ratios[ix("Threads_connected")], 0.5, "shaped like the demo")
	assert.InDelta(t, 474, got.ratios[ix("Questions")], 30, "shaped like the demo")
	assert.Greater(t, got.ratios[ix("Innodb_rows_read")], 10000.0, "shaped like the demo")
	assert.False(t, got.fired, "an ordinary load ramp from idle fired at +%.0f s as %s", got.at, got.kind)
}

func TestFullScanStormIsAPlanIncident(t *testing.T) {
	p := newPipeline()
	warm := bench
	require.False(t, p.feed(900, warm, 1, 2, 2, 3, 1, 2, 4, 2).fired)
	storm := warm
	storm.questions, storm.rowsRead, storm.selectScan, storm.connected = 3680, 82000*42, 1.2, 43
	// Threads_running peaks at 7x but never holds above 4x for 2 s; p99 swings between 11.9x and 2.6x per report.
	storm.p99, storm.p99Alt = 0.19, 0.04
	got := p.feed(180, storm, 20, 9, 14, 8, 17, 10, 12, 7)
	assert.InDelta(t, 42, got.ratios[ix("Innodb_rows_read")], 3, "shaped like the demo")
	assert.InDelta(t, 1, got.ratios[ix("Questions")], 0.1, "shaped like the demo")
	require.True(t, got.fired, "no rule fired during a 3-minute full-scan storm")
	assert.Equal(t, scrape.QueryPlan, got.kind)
}

func TestP99HeldBetweenReportsFires(t *testing.T) {
	p := newPipeline()
	require.False(t, p.feed(900, bench, 1, 2, 2, 3, 1, 2, 4, 2).fired)
	slow := bench
	slow.p99 = 0.2
	got := p.feed(30, slow, 1, 2, 2, 3, 1, 2, 4, 2)
	require.True(t, got.fired, "p99 above 4x normal for 30 s, reported every 5 s")
	assert.LessOrEqual(t, got.at, 15.0)
}

func TestWarmIncidentsStillFire(t *testing.T) {
	lock := bench
	lock.running, lock.waits, lock.questions, lock.rowsRead, lock.p99 = 18, 16, 100, 4600, 0.5
	warmFlood := bench
	warmFlood.connected, warmFlood.questions, warmFlood.maxConns = 120, 9000, 500
	idleFlood := idle
	idleFlood.connected, idleFlood.questions, idleFlood.maxConns = 120, 9000, 500
	for _, tc := range []struct {
		name      string
		base, bad load
		kind      scrape.Kind
		withinS   float64
	}{
		{"lock storm on load", bench, lock, scrape.Locks, 5},
		{"connection flood on load", bench, warmFlood, scrape.Connections, 15},
		{"connection flood from idle", idle, idleFlood, scrape.Connections, 15},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := newPipeline()
			tc.base.maxConns = tc.bad.maxConns
			require.False(t, p.feed(900, tc.base).fired)
			got := p.feed(60, tc.bad)
			require.True(t, got.fired)
			assert.LessOrEqual(t, got.at, tc.withinS)
			assert.Equal(t, tc.kind, got.kind)
		})
	}
}

// TestFloorsKeepLabIncidents replays the golden lab hour through the gated decision: every episode the
// round-3 rules fired on still fires, at most 10 s later.
func TestFloorsKeepLabIncidents(t *testing.T) {
	g := loadGolden(t)
	normals, feats, rules := NewNormals(len(Signals)), NewFeatures(len(Signals)), NewRules(Round3Rules)
	gated := make([]bool, len(g.Rows))
	for k, row := range g.Rows {
		var values [len(Signals)]*float64
		copy(values[:], row.Values)
		x := feats.Row(row.T, normals.Ratios(row.T, row.Values), false, captureStateCapS)
		gated[k], _ = rules.Decide(x, values, sample.Sample{})
	}
	episodes := 0
	for k := 0; k < len(g.Rows); k++ {
		if !g.Rows[k].Rules || (k > 0 && g.Rows[k-1].Rules) {
			continue
		}
		episodes++
		hit := false
		for j := max(0, k-15); j <= min(k+10, len(g.Rows)-1); j++ {
			hit = hit || gated[j]
		}
		assert.True(t, hit, "lab episode starting at row %d lost", k)
	}
	assert.Equal(t, 23, episodes)
}
