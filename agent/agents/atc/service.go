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
	"github.com/percona/pmm/agent/agents/atc/engine/mysql"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/explain"
	"github.com/percona/pmm/agent/agents/atc/guard"
	"github.com/percona/pmm/agent/agents/atc/metrics"
	"github.com/percona/pmm/agent/agents/atc/record"
	"github.com/percona/pmm/agent/agents/atc/sample"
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
	carry   *detect.Carry
	normals *detect.Normals
	feats   *detect.Features
	rules   *detect.Rules
	clf     detect.Classifier
	tracker *detect.Tracker
	retype  *detect.Retyper
	disk    *detect.DiskWrites
	diskNow detect.DiskWrite

	firstSample time.Time // the first sample the rules saw; the warm-up counts from it
	capture     *detect.Event
	capRatios   [len(detect.Signals)]float64
	burstOn     bool
	burstKind   scrape.Kind
	burstStart  time.Time
	incDigests  []string
	digestSecs  map[string]float64
	scrapeShare float64
	view        metrics.ServiceView
	lat         latCarry
}

func (m *manager) newService(t scrape.Target, src source) *service {
	return &service{
		m: m, name: t.ServiceName, target: t, src: src,
		rec:        record.New(recordWindowS, recordMaxBytes),
		carry:      &detect.Carry{},
		normals:    detect.NewNormals(len(detect.Signals)),
		feats:      detect.NewFeatures(len(detect.Signals)),
		rules:      detect.NewRules(detect.Round3Rules),
		clf:        detect.Round3Classifier(),
		tracker:    detect.NewTracker(t.ServiceName),
		retype:     detect.NewRetyper(),
		disk:       detect.NewDiskWrites(),
		digestSecs: make(map[string]float64),
	}
}

func (s *service) run(ctx context.Context, done chan struct{}) {
	defer close(done)
	defer s.contain()
	defer s.src.Close()
	defer s.exit()
	defer s.contain()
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

// contain turns a panic into a fault; it runs before the cleanup and again after it.
func (s *service) contain() {
	r := recover()
	if r != nil {
		s.m.fault(s.name, r)
	}
}

func (s *service) step(ctx context.Context, now time.Time) {
	smp, ok := s.src.Sample(ctx, unixSeconds(now))
	mode := s.m.cfg.ATC.Mode
	if !ok {
		if mode != config.ATCModeRecord {
			s.withoutSample(ctx, now)
		}
		return
	}
	s.rec.Add(smp)
	if mode == config.ATCModeRecord {
		return
	}
	values := s.carry.Values(smp)
	signals := detect.Values(smp)
	ratios := [len(detect.Signals)]float64(s.normals.RatiosShown(smp.Time, signals[:], values[:]))
	s.diskNow = s.disk.Observe(smp)
	open, changed := s.tracker.Open()
	since := captureStateCap
	if !changed.IsZero() {
		since = now.Sub(changed).Seconds()
	}
	x := s.feats.Row(smp.Time, ratios[:], open, since)
	fire, hard := s.rules.Decide(x, values, smp)
	if s.warming(now) {
		fire = hard != ""
	}
	v := metrics.ServiceView{
		Mode: mode, Ratios: ratios, Thresholds: detect.Round3Thresholds(), DiskWrite: s.diskNow.Ratio(),
		Actions: map[string]bool{"rules": fire},
	}
	if mode == config.ATCModeShadow {
		v.Risk = s.clf.Score(x)
		v.Actions["classifier"] = v.Risk > s.clf.Cut
	}
	s.track(ctx, now, fire, smp, ratios, hard)
	s.addDigests(smp)
	s.observe(ctx, v, smp)
}

// latCarry keeps the last latency report for detect.P99CarryS, so the exported latency does not vanish in the
// seconds between the sampler's 5 s histogram reads.
type latCarry struct {
	p50, p99 *float64
	at       float64
}

func (c *latCarry) values(smp sample.Sample) (p50, p99 *float64) {
	st := sampler.Of(smp)
	if st == nil {
		st = &sampler.Status{}
	}
	switch {
	case st.P50 != nil || st.P99 != nil:
		c.p50, c.p99, c.at = st.P50, st.P99, smp.Time
	case smp.Time-c.at > detect.P99CarryS:
		c.p50, c.p99 = nil, nil
	}
	return c.p50, c.p99
}

// warming reports whether now is in the service's warm-up, when only hard limits trigger (spec 7.5).
func (s *service) warming(now time.Time) bool {
	if s.firstSample.IsZero() {
		s.firstSample = now
		s.m.l.WithField("service", s.name).Infof("Warm-up: only hard limits trigger until %s.",
			now.Add(s.m.d.warmup).UTC().Format(time.RFC3339))
	}
	return now.Sub(s.firstSample) < s.m.d.warmup
}

// track opens and ends captures; the type of an open capture is checked every second it stays open.
func (s *service) track(ctx context.Context, now time.Time, fire bool, smp sample.Sample, ratios [len(detect.Signals)]float64, hard string) {
	ev := s.tracker.Update(now, fire)
	if ev != nil && ev.Kind == detect.EventStart {
		s.onStart(ctx, now, ev, smp, ratios, hard)
	}
	ending := ev != nil && ev.Kind == detect.EventEnd
	if !ending && s.capture != nil {
		s.checkType(ctx, now, fire, smp, ratios)
	}
	if s.burstOn {
		s.checkBurst(ctx, smp)
	}
	if ending {
		s.endCapture(*ev)
	}
}

// withoutSample keeps the guards and the capture end running while the sampler has nothing.
func (s *service) withoutSample(ctx context.Context, now time.Time) {
	ev := s.tracker.Update(now, false)
	s.retype.Observe(now, false, scrape.Unknown)
	if s.burstOn {
		s.checkBurst(ctx, sample.Sample{})
	}
	if ev != nil && ev.Kind == detect.EventEnd {
		s.endCapture(*ev)
	}
}

func (s *service) endCapture(ev detect.Event) {
	s.stopBurst("capture ended")
	s.m.metrics.IncidentEnded(s.name, ev)
	s.m.l.WithField("service", s.name).Infof("Capture %s ended.", ev.ID)
	s.capture = nil
	s.retype = detect.NewRetyper()
}

func (s *service) onStart(ctx context.Context, now time.Time, ev *detect.Event, smp sample.Sample, ratios [len(detect.Signals)]float64, hard string) {
	ev.Type = detect.TypeOf(smp, ratios, s.diskNow)
	ev.Reason = "rules"
	if hard != "" {
		ev.Reason = "hard limit: " + hard
	}
	x := s.openIncident(ev, smp, ratios)
	if s.mayBurst(ev, x) {
		s.startBurst(ctx, now, ev, smp)
	}
}

// mayBurst says whether incident ev, explained by x, may ask the guards for a burst: an unknown incident is
// recorded with its evidence but uses no burst and none of the guards' budget. A known type with unclear
// evidence still bursts: it is a typed fault whose detail is what the burst is for.
func (s *service) mayBurst(ev *detect.Event, x explain.Explanation) bool {
	if ev.Type != scrape.Unknown {
		return true
	}
	s.m.l.WithField("service", s.name).Infof("No burst for capture %s: type %s, confidence %s.", ev.ID, ev.Type, x.Confidence)
	return false
}

// openIncident explains a new incident and adds its series; the caller has set its type and reason.
func (s *service) openIncident(ev *detect.Event, smp sample.Sample, ratios [len(detect.Signals)]float64) explain.Explanation {
	x := mysql.Explain(ev.Type, s.rec.Window(smp.Time-explainWindowS, smp.Time), s.baseline())
	s.capture, s.incDigests, s.capRatios = ev, x.Digests, ratios
	s.retype.Reset(ev.At, ev.Type)
	s.m.metrics.IncidentStarted(s.name, *ev, x, ratios, s.diskNow.Ratio())
	s.m.l.WithField("service", s.name).Infof("Capture %s started: type %s, %s, cause %s (%s).", ev.ID, ev.Type, ev.Reason, x.Cause, x.Confidence)
	return x
}

// checkType acts once a different type has held (spec 7.5): an unknown incident takes the type in place,
// a typed one ends and the next incident, of the new type, opens. A running burst carries over with
// the new type's collectors and keeps its start, so the guards count it once.
func (s *service) checkType(ctx context.Context, now time.Time, fire bool, smp sample.Sample, ratios [len(detect.Signals)]float64) {
	kind := detect.TypeOf(smp, ratios, s.diskNow)
	if !s.retype.Observe(now, fire, kind) {
		return
	}
	if s.capture.Type == scrape.Unknown {
		x := s.relabel(kind, smp)
		s.handOver(ctx, now, s.capture, smp, x)
		return
	}
	end, next, ok := s.tracker.Split(now)
	if !ok {
		s.m.l.WithField("service", s.name).Debugf("Capture %s keeps type %s: no splits left.", s.capture.ID, s.capture.Type)
		return
	}
	end.Type = s.capture.Type
	s.m.metrics.IncidentEnded(s.name, end)
	s.m.l.WithField("service", s.name).Infof("Capture %s ended: type changed to %s.", end.ID, kind)
	next.Type, next.Reason = kind, "type changed from "+string(end.Type)
	x := s.openIncident(&next, smp, ratios)
	s.handOver(ctx, now, &next, smp, x)
}

// relabel gives the open unknown incident its type in place: same id and start, a new explanation.
// IncidentStarted replaces the incident's series under its id.
func (s *service) relabel(kind scrape.Kind, smp sample.Sample) explain.Explanation {
	ev := *s.capture
	ev.Type = kind
	x := mysql.Explain(kind, s.rec.Window(smp.Time-explainWindowS, smp.Time), s.baseline())
	s.capture, s.incDigests = &ev, x.Digests
	s.m.metrics.IncidentStarted(s.name, ev, x, s.capRatios, s.diskNow.Ratio())
	s.m.l.WithField("service", s.name).Infof("Capture %s typed: %s, cause %s (%s).", ev.ID, kind, x.Cause, x.Confidence)
	return x
}

// baseline is what the explanation compares the record with.
func (s *service) baseline() explain.Baseline {
	return explain.Baseline{DiskWriteMs: s.diskNow.NormalMs}
}

// handOver gives a running burst the collectors of ev's type when this service still owns the host's burst;
// otherwise the burst stops and the guards decide on a new one, like at any capture start.
// An incident that may not burst (mayBurst) stops a running burst and starts none.
func (s *service) handOver(ctx context.Context, now time.Time, ev *detect.Event, smp sample.Sample, x explain.Explanation) {
	if !s.mayBurst(ev, x) {
		s.stopBurst("capture " + ev.ID + " is " + string(x.Confidence))
		return
	}
	if s.burstOn {
		_, owns := s.m.hostFor(s.name)
		if !owns {
			s.stopBurst("the host burst belongs to another service")
		}
	}
	if !s.burstOn {
		s.startBurst(ctx, now, ev, smp)
		return
	}
	err := s.m.setBurst(s.name, &scrape.Job{Target: s.target, Kind: ev.Type})
	if err != nil {
		s.stopBurst("burst job change failed: " + err.Error())
		return
	}
	s.burstKind = ev.Type
}

// startBurst starts a burst for the incident when the guards allow it.
func (s *service) startBurst(ctx context.Context, now time.Time, ev *detect.Event, smp sample.Sample) {
	l := s.m.l.WithField("service", s.name)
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

func (s *service) free(ctx context.Context, smp sample.Sample) int {
	if smp.FreeConnections != nil {
		return *smp.FreeConnections
	}
	return s.src.FreeConnections(ctx)
}

func (s *service) checkBurst(ctx context.Context, smp sample.Sample) {
	b := guard.BurstState{Service: s.name, Started: s.burstStart, FreeConns: s.free(ctx, smp)}
	vm, owns := s.m.hostFor(s.name)
	if vm == nil || !owns {
		s.stopBurst("vmagent gone")
		return
	}
	scrapes, err := vm.Scrapes()
	if err != nil {
		s.stopBurst("burst scrapes are unreadable")
		return
	}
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
	s.scrapeShare = b.SlowestScrapeShare
	b.RSS, err = vm.RSS()
	if err != nil {
		s.stopBurst("vmagent memory is unreadable")
		return
	}
	stop, why := s.m.guards.MustStop(b)
	if stop {
		s.stopBurst("the " + string(why) + " guard")
	}
}

// exit clears the burst, ends an open capture and leaves the last view with the guards as they are now.
func (s *service) exit() {
	s.stopBurst("service stopped")
	if s.capture != nil {
		s.endCapture(detect.Event{Kind: detect.EventEnd, ID: s.capture.ID, At: s.m.d.clock(), Type: s.capture.Type})
	}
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

func (s *service) addDigests(smp sample.Sample) {
	st := sampler.Of(smp)
	if st == nil {
		return
	}
	for _, d := range st.Digests {
		if d.SecondsDelta != nil && slices.Contains(s.incDigests, d.Digest) {
			s.digestSecs[d.Digest] += *d.SecondsDelta
		}
	}
}

func (s *service) observe(ctx context.Context, v metrics.ServiceView, smp sample.Sample) {
	v.BurstActive = s.burstOn
	v.Guards = s.m.guards.Active()
	v.P50, v.P99 = s.lat.values(smp)
	v.Conns = s.free(ctx, smp)
	st := sampler.Of(smp)
	if st != nil {
		v.BlockedSessions = int(st.Status["Innodb_row_lock_current_waits"])
	}
	v.SamplerSeconds = s.src.OwnDBSeconds()
	v.ScrapeSeconds = s.scrapeShare * float64(scrape.IntervalS[s.burstKind])
	v.DigestSeconds = make(map[string]float64, len(s.digestSecs))
	for k, x := range s.digestSecs {
		v.DigestSeconds[k] = x
	}
	s.view = v
	s.m.metrics.Observe(s.name, v)
}
