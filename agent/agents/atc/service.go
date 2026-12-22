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
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/sirupsen/logrus"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine"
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

// service watches one database service through its engine; only its own goroutine calls step.
type service struct {
	m       *manager
	name    string
	target  scrape.Target
	eng     engine.Engine
	det     engine.Detector
	assist  engine.Detector
	src     engine.Source
	allowed []string
	rec     *record.Record
	normals *detect.Normals
	feats   *detect.Features
	model   detect.Model
	mode    string
	tracker *detect.Tracker
	retype  *detect.Retyper
	disk    *detect.DiskWrites
	diskNow detect.DiskWrite

	firstSample time.Time // the first sample the rules saw; the warm-up counts from it
	capture     *detect.Event
	capRatios   []float64
	burstOn     bool
	burstKind   scrape.Kind
	burstIntS   int
	burstStart  time.Time
	incDigests  []string
	digestSecs  map[string]float64
	scrapeShare float64
	view        metrics.ServiceView
}

func (m *manager) newService(t scrape.Target, eng engine.Engine, src engine.Source) (*service, error) {
	n := len(eng.Signals())
	det := eng.NewDetector(eng.Rules())
	model, modelErr := eng.Model()
	mode, why := effectiveMode(m.cfg.ATC.Mode, model, modelErr)
	if why != "" {
		m.l.WithFields(logrus.Fields{"service": t.ServiceName, "configured": m.cfg.ATC.Mode, "mode": mode}).
			Warnf("Capture mode %s runs as %s: %s.", m.cfg.ATC.Mode, mode, why)
	}
	var assist engine.Detector
	if mode == config.ATCModeShadow || mode == config.ATCModeAssist {
		assist = eng.NewDetector(detect.RuleParams{Scale: model.Assist.Scale, Hold: model.Assist.Hold, Confirm: eng.Rules().Confirm})
	}
	if got := len(det.Thresholds()); got != n {
		return nil, fmt.Errorf("engine %s has %d thresholds for %d signals", eng.Name(), got, n)
	}
	return &service{
		m: m, name: t.ServiceName, target: t, eng: eng, det: det, assist: assist, src: src,
		allowed:    allowedCollectors(eng),
		rec:        record.New(recordWindowS, recordMaxBytes),
		normals:    detect.NewNormals(n),
		feats:      detect.NewFeatures(n),
		model:      model,
		mode:       mode,
		tracker:    detect.NewTracker(t.ServiceName),
		retype:     detect.NewRetyper(),
		disk:       detect.NewDiskWrites(),
		digestSecs: make(map[string]float64),
	}, nil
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
	mode := s.mode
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
	signals, values := s.det.Values(smp)
	ratios := s.normals.RatiosShown(smp.Time, signals, values)
	s.diskNow = s.disk.Observe(smp)
	open, changed := s.tracker.Open()
	since := captureStateCap
	if !changed.IsZero() {
		since = now.Sub(changed).Seconds()
	}
	x := s.feats.Row(smp.Time, ratios, open, since)
	fire, hard := s.det.Decide(x, values, smp)
	if s.warming(now) {
		fire = hard != ""
	}
	v := metrics.ServiceView{
		Mode: mode, Ratios: ratios, Thresholds: s.det.Thresholds(), DiskWrite: s.diskNow.Ratio(),
		// In assist the rules action is the stand-alone rules detector, the baseline the assist policy is compared with.
		Actions: map[string]bool{"rules": fire},
	}
	trigger := triggerRules
	if s.assist != nil {
		assistFire, assistHard := s.assist.Decide(x, values, smp)
		v.Risk = s.model.Classifier.Score(x)
		byRules, byModel := s.assistParts(assistFire, assistHard, v.Risk, s.warming(now))
		assisting := byRules || byModel
		v.Actions["assist"] = assisting
		if mode == config.ATCModeShadow {
			v.Actions["classifier"] = v.Risk > s.model.Classifier.Cut
		}
		if mode == config.ATCModeAssist {
			fire, hard, trigger = assisting, assistHard, triggerOf(byRules, byModel)
			v.Thresholds = s.assist.Thresholds()
		}
	}
	s.track(ctx, now, fire, smp, ratios, hard, trigger)
	s.addDigests(smp)
	s.observe(ctx, v, smp)
}

// assistParts splits the assist policy's decision into its rules and its model: during the warm-up the rules
// reduce to the hard limits and the model counts for nothing, so a high score on cold normals starts no capture.
func (s *service) assistParts(assistFire bool, hard string, score float64, warming bool) (bool, bool) {
	if warming {
		return hard != "", false
	}
	return assistFire, score > s.model.Assist.Cut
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
func (s *service) track(ctx context.Context, now time.Time, fire bool, smp sample.Sample, ratios []float64, hard, trigger string) {
	ev := s.tracker.Update(now, fire)
	if ev != nil && ev.Kind == detect.EventStart {
		s.onStart(ctx, now, ev, smp, ratios, hard, trigger)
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

func (s *service) onStart(ctx context.Context, now time.Time, ev *detect.Event, smp sample.Sample, ratios []float64, hard, trigger string) {
	ev.Type = s.det.TypeOf(smp, ratios, s.diskNow)
	ev.Trigger = trigger
	ev.Reason = "rules"
	switch {
	case hard != "":
		ev.Reason = "hard limit: " + hard
	case trigger == triggerModel:
		ev.Reason = "model"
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
func (s *service) openIncident(ev *detect.Event, smp sample.Sample, ratios []float64) explain.Explanation {
	x := s.eng.Explain(ev.Type, s.rec.Window(smp.Time-explainWindowS, smp.Time), s.baseline())
	s.capture, s.incDigests, s.capRatios = ev, x.Digests, ratios
	s.retype.Reset(ev.At, ev.Type)
	s.m.metrics.IncidentStarted(s.name, *ev, x, ratios, s.diskNow.Ratio())
	s.m.l.WithField("service", s.name).Infof("Capture %s started: type %s, %s, cause %s (%s).", ev.ID, ev.Type, ev.Reason, x.Cause, x.Confidence)
	return x
}

// checkType acts once a different type has held (spec 7.5): an unknown incident takes the type in place,
// a typed one ends and the next incident, of the new type, opens. A running burst carries over with
// the new type's collectors and keeps its start, so the guards count it once.
func (s *service) checkType(ctx context.Context, now time.Time, fire bool, smp sample.Sample, ratios []float64) {
	kind := s.det.TypeOf(smp, ratios, s.diskNow)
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
	next.Type, next.Reason, next.Trigger = kind, "type changed from "+string(end.Type), s.capture.Trigger
	x := s.openIncident(&next, smp, ratios)
	s.handOver(ctx, now, &next, smp, x)
}

// relabel gives the open unknown incident its type in place: same id and start, a new explanation.
// IncidentStarted replaces the incident's series under its id.
func (s *service) relabel(kind scrape.Kind, smp sample.Sample) explain.Explanation {
	ev := *s.capture
	ev.Type = kind
	x := s.eng.Explain(kind, s.rec.Window(smp.Time-explainWindowS, smp.Time), s.baseline())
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
	job, ok := s.burstJob(ev.Type)
	if !ok {
		s.stopBurst("engine " + s.eng.Name() + " has no collectors for " + string(ev.Type))
		return
	}
	err := s.m.setBurst(s.name, job)
	if err != nil {
		s.stopBurst("burst job change failed: " + err.Error())
		return
	}
	s.burstKind, s.burstIntS = ev.Type, job.IntervalS
}

// burstJob is the burst job for an incident type with the engine's collectors; false when the engine has none for it.
func (s *service) burstJob(kind scrape.Kind) (*scrape.Job, bool) {
	collectors, intervalS, ok := s.eng.Burst(kind)
	if !ok {
		return nil, false
	}
	return &scrape.Job{Target: s.target, Kind: kind, Collectors: collectors, IntervalS: intervalS, Allowed: s.allowed}, true
}

// allowedCollectors are the engine's burst collectors of all incident types, in the order the types list them.
func allowedCollectors(eng engine.Engine) []string {
	var out []string
	for _, kind := range eng.Kinds() {
		collectors, _, _ := eng.Burst(kind)
		for _, c := range collectors {
			if !slices.Contains(out, c) {
				out = append(out, c)
			}
		}
	}
	return out
}

// startBurst starts a burst for the incident when the guards allow it.
func (s *service) startBurst(ctx context.Context, now time.Time, ev *detect.Event, smp sample.Sample) {
	l := s.m.l.WithField("service", s.name)
	vm := s.m.host()
	if vm == nil {
		return
	}
	job, ok := s.burstJob(ev.Type)
	if !ok {
		l.Infof("Burst for capture %s skipped: engine %s has no collectors for %s.", ev.ID, s.eng.Name(), ev.Type)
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
	err = s.m.setBurst(s.name, job)
	if err != nil {
		l.Warnf("Burst for capture %s failed: %s.", ev.ID, err)
		s.m.guards.Stopped(s.name)
		_ = s.m.setBurst(s.name, nil)
		return
	}
	s.burstOn, s.burstKind, s.burstIntS, s.burstStart = true, ev.Type, job.IntervalS, now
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
	interval := float64(s.burstIntS)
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
	for d, secs := range s.det.DigestSeconds(smp) {
		if slices.Contains(s.incDigests, d) {
			s.digestSecs[d] += secs
		}
	}
}

func (s *service) observe(ctx context.Context, v metrics.ServiceView, smp sample.Sample) {
	v.BurstActive = s.burstOn
	v.Guards = s.m.guards.Active()
	v.P50, v.P99 = s.det.Latency(smp)
	v.Conns = s.free(ctx, smp)
	v.BlockedSessions = s.det.BlockedSessions(smp)
	v.SamplerSeconds = s.src.OwnDBSeconds()
	v.ScrapeSeconds = s.scrapeShare * float64(s.burstIntS)
	v.DigestSeconds = make(map[string]float64, len(s.digestSecs))
	for k, x := range s.digestSecs {
		v.DigestSeconds[k] = x
	}
	s.view = v
	s.m.metrics.Observe(s.name, v)
}
