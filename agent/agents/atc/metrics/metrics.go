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

// Package metrics exports the atc_* metrics of spec 7.9 on loopback, for the burst vmagent to scrape.
package metrics

import (
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/prometheus/client_golang/prometheus"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/explain"
	"github.com/percona/pmm/agent/agents/atc/guard"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

const (
	keepIncident  = 24 * time.Hour
	maxDigestKeys = 10
	// holdEvidence keeps an incident's query and signal series after it ends, long enough to reach PMM.
	holdEvidence = 10 * time.Minute
	// An open incident always keeps its evidence; a service has at most one open (see IncidentStarted).
	// Ended incidents keep theirs for holdEvidence, at most maxEndedEvidencePerService per service, newest first,
	// and at most maxEndedEvidence in all, so a busy service cannot empty the tables of the others.
	maxEndedEvidencePerService = 4
	maxEndedEvidence           = 16
	// maxServices is how many services the guard admits per host.
	maxServices = 8
	// maxSignals is the most signals an engine may export per service.
	maxSignals = 11
	// maxEvidenceSeries is the worst case of atc_incident_query_seconds plus atc_incident_signal_value series:
	// (8 open + 16 ended incidents) x (11 signals + disk write latency + 10 statements) = 528.
	maxEvidenceSeries = (maxServices + maxEndedEvidence) * (maxSignals + 1 + maxDigestKeys)
	maxTextRunes      = 200
)

// identity are the target labels every series carries; the exporter's own labels are left out.
var identity = []string{"service_name", "node_name", "environment", "cluster", "replication_set"}

// labelNames are the labels every service series starts with: the identity, then the service's engine.
var labelNames = append(slices.Clone(identity), "engine")

var digestRE = regexp.MustCompile(`^([0-9a-f]{32}|[0-9a-f]{64})$`)

// ServiceView is what the manager observed for one service in the last tick; Ratios and Thresholds follow the
// service's signals and DiskWrite is the disk write latency as a ratio to its normal.
type ServiceView struct {
	Mode               string
	Risk               float64
	Ratios, Thresholds []float64
	DiskWrite          float64
	Actions            map[string]bool
	BurstActive        bool
	Guards             map[guard.Name]bool
	P50, P99           *float64
	Conns              int
	BlockedSessions    int
	SamplerSeconds     float64
	ScrapeSeconds      float64
	DigestSeconds      map[string]float64
}

type incident struct {
	service    string
	id         string
	kind       scrape.Kind
	cause      explain.Cause
	confidence explain.Confidence
	trigger    string
	start      time.Time
	end        *time.Time
	evidence   *evidence
}

// evidence is what an incident exports while open and for holdEvidence after its end.
type evidence struct {
	queries   []explain.Query
	ratios    []float64
	diskWrite float64
}

type service struct {
	labels  []string
	signals []string
	view    *ServiceView
	bursts  float64
	// starts count the 0 to 1 edges of each policy action.
	starts map[string]float64
}

// Metrics is a prometheus.Collector of the atc_* metrics; it is safe for concurrent use.
type Metrics struct {
	clock  func() time.Time
	models map[string]string

	mu        sync.Mutex
	services  map[string]*service
	incidents map[string]*incident
}

// New returns empty metrics that export one atc_model_info series per engine in models, keyed by engine name.
func New(models map[string]string) *Metrics {
	return &Metrics{
		clock: time.Now, models: maps.Clone(models),
		services: make(map[string]*service), incidents: make(map[string]*incident),
	}
}

func (m *Metrics) get(name string) *service {
	s, ok := m.services[name]
	if !ok {
		s = &service{labels: make([]string, len(labelNames)), starts: make(map[string]float64)}
		s.labels[0] = name
		m.services[name] = s
	}
	return s
}

// SetService sets a service's engine, signals and identity labels, the latter from its scrape target labels;
// it refuses an engine with more than maxSignals signals.
func (m *Metrics) SetService(name, engine string, signals []string, labels map[string]string) error {
	if len(signals) > maxSignals {
		return fmt.Errorf("engine %s has %d signals, at most %d are exported", engine, len(signals), maxSignals)
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	s := m.get(name)
	for i, l := range identity {
		s.labels[i] = labels[l]
	}
	if s.labels[0] == "" {
		s.labels[0] = name
	}
	s.labels[len(identity)] = engine
	s.signals = slices.Clone(signals)
	return nil
}

// RemoveService drops a service, its incidents and their series.
func (m *Metrics) RemoveService(name string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	delete(m.services, name)
	maps.DeleteFunc(m.incidents, func(_ string, inc *incident) bool { return inc.service == name })
}

// Observe stores the latest view of a service; a burst that became active counts in atc_bursts_total.
func (m *Metrics) Observe(name string, v ServiceView) {
	m.mu.Lock()
	defer m.mu.Unlock()
	s := m.get(name)
	if v.BurstActive && (s.view == nil || !s.view.BurstActive) {
		s.bursts++
	}
	for policy, on := range v.Actions {
		if on && (s.view == nil || !s.view.Actions[policy]) {
			s.starts[policy]++
		} else if _, ok := s.starts[policy]; !ok {
			s.starts[policy] = 0
		}
	}
	s.view = &v
}

// IncidentStarted adds the series of a new incident, with its queries and the signal ratios at detection, diskWrite
// among them. A service has one capture at a time, so an incident of the service still open here is stale: it ends now.
func (m *Metrics) IncidentStarted(name string, e detect.Event, x explain.Explanation, ratios []float64, diskWrite float64) {
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, inc := range m.incidents {
		if inc.service == name && inc.end == nil {
			inc.end = new(e.At)
		}
	}
	m.incidents[e.ID] = &incident{
		service: name, id: e.ID, kind: e.Type, cause: x.Cause, confidence: x.Confidence, trigger: e.Trigger, start: e.At,
		evidence: &evidence{queries: slices.Clone(x.Queries), ratios: slices.Clone(ratios), diskWrite: diskWrite},
	}
	m.capEvidence()
}

// capEvidence keeps the evidence of open incidents and drops that of ended incidents beyond
// maxEndedEvidencePerService for their service or maxEndedEvidence in all, newest end first.
func (m *Metrics) capEvidence() {
	var ended []*incident
	for _, inc := range m.incidents {
		if inc.evidence != nil && inc.end != nil {
			ended = append(ended, inc)
		}
	}
	slices.SortFunc(ended, func(a, b *incident) int {
		if c := b.end.Compare(*a.end); c != 0 {
			return c
		}
		if c := b.start.Compare(a.start); c != 0 {
			return c
		}
		return strings.Compare(b.id, a.id)
	})
	perService, kept := make(map[string]int), 0
	for _, inc := range ended {
		if kept == maxEndedEvidence || perService[inc.service] == maxEndedEvidencePerService {
			inc.evidence = nil
			continue
		}
		perService[inc.service]++
		kept++
	}
}

// IncidentEnded marks an incident ended; its evidence is held as capEvidence allows, its other series 24 h.
func (m *Metrics) IncidentEnded(_ string, e detect.Event) {
	m.mu.Lock()
	defer m.mu.Unlock()
	inc, ok := m.incidents[e.ID]
	if ok && inc.end == nil {
		inc.end = new(e.At)
		m.capEvidence()
	}
}

func desc(name, help string, extra ...string) *prometheus.Desc {
	return prometheus.NewDesc(name, help, append(slices.Clone(labelNames), extra...), nil)
}

const queryHelp = "Statements of an incident, with normalized digest text: the blocker (how long its transaction " +
	"was known open, s; an idle blocker whose statement is unknown has no digest and the text 'idle in transaction'), " +
	"its waiters (longest wait, s) and the top digests (statement time, s)."

var (
	descMode       = desc("atc_mode", "Capture mode of the service; the mode label carries it.", "mode")
	descRisk       = desc("atc_risk", "Shadow classifier score, 0 to 1.")
	descSignal     = desc("atc_signal_value", "Signal as a ratio to the service's own normal.", "signal")
	descThreshold  = desc("atc_signal_threshold", "Rules threshold for the signal ratio; 0 when the signal has no rule.", "signal")
	descAction     = desc("atc_policy_action", "1 when the policy would start a capture now.", "policy")
	descStarts     = desc("atc_policy_starts_total", "Times the policy action went from 0 to 1.", "policy")
	descBurst      = desc("atc_burst_active", "1 while a burst runs for the service.")
	descBursts     = desc("atc_bursts_total", "Bursts started for the service.")
	descGuard      = desc("atc_guard_active", "1 while the guard blocks or stops bursts.", "guard")
	descActive     = desc("atc_incident_active", "1 while an incident of the type is open.", "type")
	descInfo       = desc("atc_incident_info", "Incident type, cause and confidence.", "id", "type", "cause", "confidence", "trigger")
	descStart      = desc("atc_incident_start_timestamp_seconds", "Incident start time.", "id")
	descEnd        = desc("atc_incident_end_timestamp_seconds", "Incident end time.", "id")
	descBlocked    = desc("atc_blocked_sessions", "Sessions waiting for row locks.")
	descQuery      = desc("atc_incident_query_seconds", queryHelp, "id", "role", "digest", "text")
	descIncSignal  = desc("atc_incident_signal_value", "Signal ratio to the service's normal when the incident started.", "id", "signal")
	descDigestWait = desc("atc_digest_wait_seconds_total", "Statement time of an incident digest.", "digest")
	descLatency    = desc("atc_latency_seconds", "Statement latency over the last 15 s.", "quantile")
	descSampler    = desc("atc_sampler_seconds_total", "Database time used by the sampler.")
	descConns      = desc("atc_connections", "Connections the PMM user may still open.")
	descScrape     = desc("atc_scrape_duration_seconds", "Slowest burst scrape of the last tick.")
	descModel      = prometheus.NewDesc("atc_model_info", "Classifier version in use per engine.", []string{"engine", "version"}, nil)
)

// Describe sends nothing: label sets follow the services, so the collector is unchecked.
func (m *Metrics) Describe(chan<- *prometheus.Desc) {}

// Collect sends the current series and drops incidents ended more than 24 h ago.
func (m *Metrics) Collect(ch chan<- prometheus.Metric) {
	m.mu.Lock()
	defer m.mu.Unlock()
	now := m.clock()
	for _, engine := range slices.Sorted(maps.Keys(m.models)) {
		ch <- prometheus.MustNewConstMetric(descModel, prometheus.GaugeValue, 1, engine, m.models[engine])
	}
	for _, name := range slices.Sorted(maps.Keys(m.services)) {
		m.collectService(ch, m.services[name])
	}
	open := make(map[string]map[scrape.Kind]bool)
	for id, inc := range m.incidents {
		if inc.end != nil && now.Sub(*inc.end) > keepIncident {
			delete(m.incidents, id)
			continue
		}
		s, ok := m.services[inc.service]
		if !ok {
			continue
		}
		if open[inc.service] == nil {
			open[inc.service] = make(map[scrape.Kind]bool)
		}
		open[inc.service][inc.kind] = open[inc.service][inc.kind] || inc.end == nil
		collectIncident(ch, s, inc, now)
	}
	for name, byKind := range open {
		for kind, active := range byKind {
			gauge(ch, descActive, b2f(active), m.services[name].labels, string(kind))
		}
	}
}

func collectIncident(ch chan<- prometheus.Metric, s *service, inc *incident, now time.Time) {
	l := s.labels
	gauge(ch, descInfo, 1, l, inc.id, string(inc.kind), string(inc.cause), string(inc.confidence), inc.trigger)
	gauge(ch, descStart, float64(inc.start.Unix()), l, inc.id)
	if inc.end != nil {
		gauge(ch, descEnd, float64(inc.end.Unix()), l, inc.id)
	}
	if inc.evidence == nil {
		return
	}
	if inc.end != nil && now.Sub(*inc.end) > holdEvidence {
		inc.evidence = nil
		return
	}
	for i, sig := range s.signals {
		gauge(ch, descIncSignal, at(inc.evidence.ratios, i), l, inc.id, sig)
	}
	gauge(ch, descIncSignal, inc.evidence.diskWrite, l, inc.id, detect.DiskWriteSignal)
	seen := make(map[string]bool)
	for _, q := range inc.evidence.queries {
		key := string(q.Role) + " " + q.Digest
		if len(seen) == maxDigestKeys || seen[key] || !exportable(q) {
			continue
		}
		seen[key] = true
		gauge(ch, descQuery, q.Seconds, l, inc.id, string(q.Role), q.Digest, exportText(q.Text))
	}
}

// exportable says whether a statement may be a series: it has a digest, or it is the idle blocker row, whose digest
// is empty and whose text is the fixed explain.IdleInTransaction.
func exportable(q explain.Query) bool {
	if q.Digest == "" {
		return q.Role == explain.Blocker && q.Text == explain.IdleInTransaction
	}
	return digestRE.MatchString(q.Digest)
}

// exportText collapses white space and cuts digest text to maxTextRunes; text with a quote is withheld,
// since a normalized digest has no quoted literals and such text may carry one.
func exportText(text string) string {
	if strings.ContainsAny(text, `'"`) {
		return ""
	}
	r := []rune(strings.Join(strings.Fields(text), " "))
	return string(r[:min(len(r), maxTextRunes)])
}

func (m *Metrics) collectService(ch chan<- prometheus.Metric, s *service) {
	v := s.view
	if v == nil {
		return
	}
	l := s.labels
	gauge(ch, descMode, 1, l, v.Mode)
	gauge(ch, descRisk, v.Risk, l)
	for i, sig := range s.signals {
		gauge(ch, descSignal, at(v.Ratios, i), l, sig)
		gauge(ch, descThreshold, at(v.Thresholds, i), l, sig)
	}
	gauge(ch, descSignal, v.DiskWrite, l, detect.DiskWriteSignal)
	gauge(ch, descThreshold, 0, l, detect.DiskWriteSignal)
	for _, policy := range slices.Sorted(maps.Keys(v.Actions)) {
		gauge(ch, descAction, b2f(v.Actions[policy]), l, policy)
		ch <- prometheus.MustNewConstMetric(descStarts, prometheus.CounterValue, s.starts[policy], append(slices.Clone(l), policy)...)
	}
	gauge(ch, descBurst, b2f(v.BurstActive), l)
	ch <- prometheus.MustNewConstMetric(descBursts, prometheus.CounterValue, s.bursts, l...)
	for _, g := range slices.Sorted(maps.Keys(v.Guards)) {
		gauge(ch, descGuard, b2f(v.Guards[g]), l, string(g))
	}
	gauge(ch, descBlocked, float64(v.BlockedSessions), l)
	keys := slices.Sorted(maps.Keys(v.DigestSeconds))
	kept := 0
	for _, d := range keys {
		if kept == maxDigestKeys || !digestRE.MatchString(d) {
			continue
		}
		kept++
		ch <- prometheus.MustNewConstMetric(descDigestWait, prometheus.CounterValue, v.DigestSeconds[d], append(slices.Clone(l), d)...)
	}
	for q, p := range map[float64]*float64{0.5: v.P50, 0.99: v.P99} {
		if p != nil {
			gauge(ch, descLatency, *p, l, strconv.FormatFloat(q, 'f', -1, 64))
		}
	}
	ch <- prometheus.MustNewConstMetric(descSampler, prometheus.CounterValue, v.SamplerSeconds, l...)
	gauge(ch, descConns, float64(v.Conns), l)
	gauge(ch, descScrape, v.ScrapeSeconds, l)
}

func gauge(ch chan<- prometheus.Metric, d *prometheus.Desc, v float64, labels []string, extra ...string) {
	ch <- prometheus.MustNewConstMetric(d, prometheus.GaugeValue, v, append(slices.Clone(labels), extra...)...)
}

// at is xs[i], or 0 when xs is shorter.
func at(xs []float64, i int) float64 {
	if i >= len(xs) {
		return 0
	}
	return xs[i]
}

func b2f(b bool) float64 {
	if b {
		return 1
	}
	return 0
}
