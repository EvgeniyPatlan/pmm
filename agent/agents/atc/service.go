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
	"slices"
	"strings"
	"time"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/explain"
	"github.com/percona/pmm/agent/agents/atc/guard"
	"github.com/percona/pmm/agent/agents/atc/metrics"
	"github.com/percona/pmm/agent/agents/atc/record"
	"github.com/percona/pmm/agent/agents/atc/sampler"
	"github.com/percona/pmm/agent/agents/atc/scrape"
	"github.com/percona/pmm/agent/config"
)

const (
	recordWindowS   = 60.0
	recordMaxBytes  = 16 << 20
	explainWindowS  = 60.0
	captureStateCap = 600.0
)

// service watches one MySQL service; only its own goroutine calls step.
type service struct {
	m       *manager
	name    string
	target  scrape.Target
	src     source
	rec     *record.Record
	normals *detect.Normals
	feats   *detect.Features
	rules   *detect.Rules
	clf     detect.Classifier
	tracker *detect.Tracker

	capture     *detect.Event
	burstOn     bool
	burstKind   scrape.Kind
	burstStart  time.Time
	incDigests  []string
	digestSecs  map[string]float64
	scrapeShare float64
	view        metrics.ServiceView
}

func (m *manager) newService(t scrape.Target, src source) *service {
	return &service{
		m: m, name: t.ServiceName, target: t, src: src,
		rec:        record.New(recordWindowS, recordMaxBytes),
		normals:    detect.NewNormals(),
		feats:      detect.NewFeatures(),
		rules:      detect.NewRules(detect.Round3Rules),
		clf:        detect.Round3Classifier(),
		tracker:    detect.NewTracker(t.ServiceName),
		digestSecs: make(map[string]float64),
	}
}

func (s *service) run(ctx context.Context, done chan struct{}) {
	defer close(done)
	defer s.src.Close()
	defer s.exit()
	defer func() {
		r := recover()
		if r != nil {
			s.m.fault(s.name, r)
		}
	}()
	t := time.NewTicker(s.m.d.tick)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			s.step(ctx, s.m.d.clock())
		}
	}
}

func (s *service) step(ctx context.Context, now time.Time) {
	smp, ok := s.src.Sample(ctx, unixSeconds(now))
	if !ok {
		return
	}
	s.rec.Add(smp)
	mode := s.m.cfg.ATC.Mode
	if mode == config.ATCModeRecord {
		return
	}
	ratios := s.normals.Ratios(smp.Time, detect.Values(smp))
	open, changed := s.tracker.Open()
	since := captureStateCap
	if !changed.IsZero() {
		since = now.Sub(changed).Seconds()
	}
	x := s.feats.Row(smp.Time, ratios, open, since)
	fire, hard := s.rules.Decide(x, smp)
	v := metrics.ServiceView{
		Mode: mode, Ratios: ratios, Thresholds: detect.Thresholds(detect.Round3Rules),
		Actions: map[string]bool{"rules": fire},
	}
	if mode == config.ATCModeShadow {
		v.Risk = s.clf.Score(x)
		v.Actions["classifier"] = v.Risk > s.clf.Cut
	}
	ev := s.tracker.Update(now, fire)
	if ev != nil && ev.Kind == detect.EventStart {
		s.onStart(ctx, now, ev, smp, ratios, hard)
	}
	if s.burstOn {
		s.checkBurst(ctx, now, smp)
	}
	if ev != nil && ev.Kind == detect.EventEnd {
		s.stopBurst("capture ended")
		s.m.metrics.IncidentEnded(s.name, *ev)
		s.m.l.WithField("service", s.name).Infof("Capture %s ended.", ev.ID)
		s.capture = nil
	}
	s.addDigests(smp)
	s.observe(ctx, v, smp)
}

func (s *service) onStart(ctx context.Context, now time.Time, ev *detect.Event, smp sampler.Sample, ratios [len(detect.Signals)]float64, hard string) {
	ev.Type = detect.TypeOf(smp, ratios)
	ev.Reason = "rules"
	if hard != "" {
		ev.Reason = "hard limit: " + hard
	}
	x := explain.Explain(ev.Type, s.rec.Window(smp.Time-explainWindowS, smp.Time))
	s.capture, s.incDigests = ev, x.Digests
	s.m.metrics.IncidentStarted(s.name, *ev, x)
	l := s.m.l.WithField("service", s.name)
	l.Infof("Capture %s started: type %s, %s, cause %s (%s).", ev.ID, ev.Type, ev.Reason, x.Cause, x.Confidence)
	vm := s.m.host()
	if vm == nil {
		return
	}
	rss, err := vm.RSS()
	if err != nil {
		l.Warnf("Burst skipped, vmagent memory is unreadable: %s.", err)
		return
	}
	ok, blocked := s.m.guards.MayStart(s.name, s.free(ctx, smp), rss, s.m.d.cpuShare())
	if !ok {
		l.Infof("Burst for capture %s blocked by the %s guard.", ev.ID, blocked)
		return
	}
	s.m.guards.Started(s.name)
	err = s.m.setBurst(s.name, &scrape.Job{Target: s.target, Kind: ev.Type})
	if err != nil {
		l.Warnf("Burst for capture %s failed: %s.", ev.ID, err)
		s.m.guards.Stopped(s.name)
		_ = s.m.setBurst(s.name, nil)
		return
	}
	s.burstOn, s.burstKind, s.burstStart = true, ev.Type, now
}

func (s *service) free(ctx context.Context, smp sampler.Sample) int {
	if smp.FreeConnections != nil {
		return *smp.FreeConnections
	}
	return s.src.FreeConnections(ctx)
}

func (s *service) checkBurst(ctx context.Context, now time.Time, smp sampler.Sample) {
	b := guard.BurstState{Service: s.name, Started: s.burstStart, FreeConns: s.free(ctx, smp)}
	vm := s.m.host()
	if vm == nil {
		s.stopBurst("vmagent gone")
		return
	}
	scrapes, err := vm.Scrapes()
	if err == nil {
		interval := float64(scrape.IntervalS[s.burstKind])
		for _, sc := range scrapes {
			if sc.Job != "atc_burst" {
				continue
			}
			b.SlowestScrapeShare = max(b.SlowestScrapeShare, sc.Duration/interval)
			if sc.Error != "" && strings.Contains(strings.ToLower(sc.Error), "timeout") {
				b.ScrapeTimeouts++
			}
		}
	}
	s.scrapeShare = b.SlowestScrapeShare
	b.RSS, _ = vm.RSS()
	stop, why := s.m.guards.MustStop(b)
	if stop {
		s.stopBurst("the " + string(why) + " guard")
	}
	_ = now
}

// exit clears the burst and leaves the last view with the guards as they are now.
func (s *service) exit() {
	s.stopBurst("service stopped")
	if s.view.Mode == "" {
		return
	}
	s.view.Guards = s.m.guards.Active()
	s.m.metrics.Observe(s.name, s.view)
}

func (s *service) stopBurst(why string) {
	if !s.burstOn {
		return
	}
	s.burstOn = false
	err := s.m.setBurst(s.name, nil)
	if err != nil {
		s.m.l.WithField("service", s.name).Warnf("Removing the burst job failed: %s.", err)
	}
	s.m.guards.Stopped(s.name)
	s.m.l.WithField("service", s.name).Infof("Burst stopped: %s.", why)
	s.view.BurstActive = false
	s.m.metrics.Observe(s.name, s.view)
}

func (s *service) addDigests(smp sampler.Sample) {
	for _, d := range smp.Digests {
		if d.SecondsDelta != nil && slices.Contains(s.incDigests, d.Digest) {
			s.digestSecs[d.Digest] += *d.SecondsDelta
		}
	}
}

func (s *service) observe(ctx context.Context, v metrics.ServiceView, smp sampler.Sample) {
	v.BurstActive = s.burstOn
	v.Guards = s.m.guards.Active()
	v.P50, v.P99 = smp.P50, smp.P99
	v.Conns = s.free(ctx, smp)
	v.BlockedSessions = int(smp.Status["Innodb_row_lock_current_waits"])
	v.SamplerSeconds = s.src.OwnDBSeconds()
	v.ScrapeSeconds = s.scrapeShare * float64(scrape.IntervalS[s.burstKind])
	v.DigestSeconds = make(map[string]float64, len(s.digestSecs))
	for k, x := range s.digestSecs {
		v.DigestSeconds[k] = x
	}
	s.view = v
	s.m.metrics.Observe(s.name, v)
}
