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

package metrics

import (
	"fmt"
	"io"
	"net/http"
	"regexp"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/prometheus/client_golang/prometheus"
	dto "github.com/prometheus/client_model/go"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/explain"
	"github.com/percona/pmm/agent/agents/atc/guard"
	"github.com/percona/pmm/agent/agents/atc/scrape"
)

const (
	digestA = "6d0f8f0c3f2a6c4c1f0b7a1e2d3c4b5a6d0f8f0c3f2a6c4c1f0b7a1e2d3c4b5a"
	digestB = "0123456789abcdef0123456789abcdef"
)

// testSignals are eleven signals named like the MySQL engine's.
var testSignals = []string{
	"Threads_running", "Threads_connected", "Innodb_row_lock_current_waits", "Innodb_row_lock_waits",
	"Innodb_row_lock_time", "Questions", "Innodb_buffer_pool_reads", "Innodb_rows_read", "Select_scan",
	"Aborted_connects", "p99_ms",
}

func ratios() []float64 {
	r := make([]float64, len(testSignals))
	for i := range r {
		r[i] = float64(i + 1)
	}
	return r
}

func lockQueries() []explain.Query {
	return []explain.Query{
		{Role: explain.Blocker, Digest: digestA, Text: "UPDATE `t` SET `v` = ? WHERE `id` = ?", Seconds: 19},
		{Role: explain.Waiter, Digest: digestB, Text: "INSERT INTO `t` VALUES (?)", Seconds: 12},
		{Role: explain.Top, Digest: digestA, Text: "UPDATE `t` SET `v` = ? WHERE `id` = ?", Seconds: 40},
	}
}

func f(v float64) *float64 { return &v }

func view() ServiceView {
	r, th := make([]float64, len(testSignals)), make([]float64, len(testSignals))
	for i := range r {
		r[i], th[i] = 1.2, 4
	}
	return ServiceView{
		Mode: "shadow", Risk: 0.3, Ratios: r, Thresholds: th, DiskWrite: 7.5,
		Actions:     map[string]bool{"rules": false, "classifier": true},
		BurstActive: true, Guards: map[guard.Name]bool{guard.CPU: true},
		P50: f(0.001), P99: f(0.02), Conns: 9, BlockedSessions: 3,
		SamplerSeconds: 1.5, ScrapeSeconds: 0.2,
		DigestSeconds: map[string]float64{digestA: 2.5, "not-a-digest": 1},
	}
}

func gather(t *testing.T, m *Metrics) map[string]*dto.MetricFamily {
	t.Helper()
	reg := prometheus.NewPedanticRegistry()
	require.NoError(t, reg.Register(m))
	mfs, err := reg.Gather()
	require.NoError(t, err)
	out := make(map[string]*dto.MetricFamily)
	for _, mf := range mfs {
		out[mf.GetName()] = mf
	}
	return out
}

func setup(t *testing.T) (*Metrics, *time.Time) {
	t.Helper()
	now := time.Unix(1_800_000_000, 0)
	m := New(map[string]string{"mysql": "round3-cba454d"})
	m.clock = func() time.Time { return now }
	require.NoError(t, m.SetService("db1", "mysql", testSignals, map[string]string{"service_name": "db1", "node_name": "n1", "environment": "lab", "agent_type": "mysqld_exporter", "agent_id": "x"}))
	m.Observe("db1", view())
	m.IncidentStarted("db1", detect.Event{Kind: detect.EventStart, ID: "db1-1", At: now, Type: scrape.Locks},
		explain.Explanation{
			Cause: explain.LockContention, Confidence: explain.Clear, Digests: []string{digestA},
			Queries: lockQueries(),
		}, ratios(), 10)
	return m, &now
}

func TestMinimumSetPresent(t *testing.T) {
	m, _ := setup(t)
	got := gather(t, m)
	for _, name := range []string{
		"atc_mode", "atc_risk", "atc_signal_value", "atc_signal_threshold", "atc_policy_action", "atc_burst_active",
		"atc_bursts_total", "atc_guard_active", "atc_incident_active", "atc_incident_info",
		"atc_incident_start_timestamp_seconds", "atc_blocked_sessions", "atc_digest_wait_seconds_total",
		"atc_latency_seconds", "atc_sampler_seconds_total", "atc_connections", "atc_scrape_duration_seconds", "atc_model_info",
		"atc_incident_query_seconds", "atc_incident_signal_value",
	} {
		assert.Contains(t, got, name)
	}
	for _, m := range got["atc_signal_value"].GetMetric() {
		assert.Contains(t, labels(m), "service_name")
	}
	assert.Len(t, got["atc_signal_value"].GetMetric(), len(testSignals)+1)
}

func TestDiskWriteSignal(t *testing.T) {
	m, _ := setup(t)
	got := gather(t, m)
	values, thresholds := make(map[string]float64), make(map[string]float64)
	for _, metric := range got["atc_signal_value"].GetMetric() {
		values[labels(metric)["signal"]] = metric.GetGauge().GetValue()
	}
	for _, metric := range got["atc_signal_threshold"].GetMetric() {
		thresholds[labels(metric)["signal"]] = metric.GetGauge().GetValue()
	}
	assert.InDelta(t, 7.5, values[detect.DiskWriteSignal], 1e-9, "as a ratio to its normal")
	require.Contains(t, thresholds, detect.DiskWriteSignal)
	assert.Zero(t, thresholds[detect.DiskWriteSignal], "it types incidents but has no trigger rule")
}

func labels(m *dto.Metric) map[string]string {
	out := make(map[string]string)
	for _, l := range m.GetLabel() {
		out[l.GetName()] = l.GetValue()
	}
	return out
}

func TestIdentityLabelsOnly(t *testing.T) {
	m, _ := setup(t)
	l := labels(gather(t, m)["atc_risk"].GetMetric()[0])
	assert.Equal(t, map[string]string{"service_name": "db1", "node_name": "n1", "environment": "lab", "cluster": "", "replication_set": "", "engine": "mysql"}, l)
}

func TestNoForbiddenLabels(t *testing.T) {
	m, _ := setup(t)
	hex := regexp.MustCompile(`^([0-9a-f]{32}|[0-9a-f]{64})$`)
	for _, mf := range gather(t, m) {
		for _, metric := range mf.GetMetric() {
			for name, value := range labels(metric) {
				assert.NotContains(t, []string{"user", "host", "session", "query", "sql"}, name)
				if name == "digest" {
					assert.Regexp(t, hex, value)
				}
			}
		}
	}
}

func TestIncidentSeriesDropped24h(t *testing.T) {
	m, now := setup(t)
	*now = now.Add(10 * time.Minute)
	m.IncidentEnded("db1", detect.Event{Kind: detect.EventEnd, ID: "db1-1", At: *now})
	got := gather(t, m)
	assert.Contains(t, got, "atc_incident_end_timestamp_seconds")
	assert.Contains(t, got, "atc_incident_info")
	assert.InDelta(t, 0.0, got["atc_incident_active"].GetMetric()[0].GetGauge().GetValue(), 1e-9)
	*now = now.Add(24*time.Hour - time.Second)
	assert.Contains(t, gather(t, m), "atc_incident_info")
	*now = now.Add(2 * time.Second)
	got = gather(t, m)
	for _, name := range []string{"atc_incident_info", "atc_incident_start_timestamp_seconds", "atc_incident_end_timestamp_seconds"} {
		assert.NotContains(t, got, name)
	}
}

func TestPolicyActionShadow(t *testing.T) {
	m, _ := setup(t)
	actions := make(map[string]float64)
	for _, metric := range gather(t, m)["atc_policy_action"].GetMetric() {
		actions[labels(metric)["policy"]] = metric.GetGauge().GetValue()
	}
	assert.Equal(t, map[string]float64{"rules": 0, "classifier": 1}, actions)
}

func TestPolicyStartsCountEdges(t *testing.T) {
	m := New(map[string]string{"mysql": "round3-cba454d"})
	require.NoError(t, m.SetService("db1", "mysql", testSignals, map[string]string{"service_name": "db1"}))
	for _, on := range []bool{false, true, true, false, true} {
		v := view()
		v.Actions = map[string]bool{"rules": on, "classifier": false}
		m.Observe("db1", v)
	}
	starts := make(map[string]float64)
	for _, metric := range gather(t, m)["atc_policy_starts_total"].GetMetric() {
		starts[labels(metric)["policy"]] = metric.GetCounter().GetValue()
		assert.Equal(t, "db1", labels(metric)["service_name"])
	}
	assert.Equal(t, map[string]float64{"rules": 2, "classifier": 0}, starts)
}

func TestBurstsCountedOnRisingEdge(t *testing.T) {
	m, _ := setup(t)
	v := view()
	m.Observe("db1", v)
	v.BurstActive = false
	m.Observe("db1", v)
	v.BurstActive = true
	m.Observe("db1", v)
	assert.InDelta(t, 2.0, gather(t, m)["atc_bursts_total"].GetMetric()[0].GetCounter().GetValue(), 1e-9)
}

func TestServeLoopbackOnly(t *testing.T) {
	l, err := listen(0)
	require.NoError(t, err)
	assert.True(t, strings.HasPrefix(l.Addr().String(), "127.0.0.1:"))
	require.NoError(t, l.Close())

	m, _ := setup(t)
	l, err = listen(0)
	require.NoError(t, err)
	addr := l.Addr().String()
	go func() { _ = serve(t.Context(), m, l) }()
	resp, err := http.Get("http://" + addr + "/metrics") //nolint:noctx
	require.NoError(t, err)
	body, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	assert.Contains(t, string(body), "atc_risk")
}

func TestIncidentEvidenceSeries(t *testing.T) {
	m, _ := setup(t)
	got := gather(t, m)
	queries := make(map[string]float64)
	for _, metric := range got["atc_incident_query_seconds"].GetMetric() {
		l := labels(metric)
		assert.Equal(t, "db1", l["service_name"])
		assert.Equal(t, "n1", l["node_name"])
		queries[l["id"]+" "+l["role"]+" "+l["digest"]+" "+l["text"]] = metric.GetGauge().GetValue()
	}
	assert.Equal(t, map[string]float64{
		"db1-1 blocker " + digestA + " UPDATE `t` SET `v` = ? WHERE `id` = ?": 19,
		"db1-1 waiter " + digestB + " INSERT INTO `t` VALUES (?)":             12,
		"db1-1 top " + digestA + " UPDATE `t` SET `v` = ? WHERE `id` = ?":     40,
	}, queries)
	signals := make(map[string]float64)
	for _, metric := range got["atc_incident_signal_value"].GetMetric() {
		assert.Equal(t, "db1-1", labels(metric)["id"])
		signals[labels(metric)["signal"]] = metric.GetGauge().GetValue()
	}
	require.Len(t, signals, len(testSignals)+1)
	assert.InDelta(t, 3.0, signals["Innodb_row_lock_current_waits"], 1e-9)
	assert.InDelta(t, 10.0, signals[detect.DiskWriteSignal], 1e-9)
}

func TestIncidentEvidenceHeldTenMinutes(t *testing.T) {
	m, now := setup(t)
	*now = now.Add(2 * time.Minute)
	m.IncidentEnded("db1", detect.Event{Kind: detect.EventEnd, ID: "db1-1", At: *now})
	*now = now.Add(10*time.Minute - time.Second)
	got := gather(t, m)
	assert.Contains(t, got, "atc_incident_query_seconds")
	assert.Contains(t, got, "atc_incident_signal_value")
	*now = now.Add(2 * time.Second)
	got = gather(t, m)
	assert.NotContains(t, got, "atc_incident_query_seconds")
	assert.NotContains(t, got, "atc_incident_signal_value")
	assert.Contains(t, got, "atc_incident_info", "the incident itself stays for 24 h")
}

func TestIncidentEvidenceBounded(t *testing.T) {
	m, now := setup(t)
	many := []explain.Query{
		{Role: explain.Top, Digest: fmt.Sprintf("%032x", 0), Text: "SELECT ?"},
		{Role: explain.Blocker, Digest: "not-a-digest", Text: "SELECT ?"},
	}
	for i := range 15 {
		many = append(many, explain.Query{Role: explain.Top, Digest: fmt.Sprintf("%032x", i), Text: "SELECT ?", Seconds: 1})
	}
	for i := range 40 {
		*now = now.Add(time.Second)
		m.IncidentStarted("db1", detect.Event{Kind: detect.EventStart, ID: fmt.Sprintf("db1-x%d", i), At: *now, Type: scrape.Unknown},
			explain.Explanation{Cause: explain.Unknown, Confidence: explain.Unclear, Queries: many}, ratios(), 1)
	}
	got := gather(t, m)
	perID := make(map[string]int)
	for _, metric := range got["atc_incident_query_seconds"].GetMetric() {
		perID[labels(metric)["id"]]++
		assert.NotEqual(t, "not-a-digest", labels(metric)["digest"])
	}
	assert.Len(t, perID, 1+maxEndedEvidencePerService, "the open incident and the newest ended ones keep their evidence")
	assert.Contains(t, perID, "db1-x39")
	assert.Contains(t, perID, "db1-x35")
	assert.NotContains(t, perID, "db1-x34")
	assert.NotContains(t, perID, "db1-1")
	for id, n := range perID {
		assert.Equal(t, maxDigestKeys, n, id)
	}
	assert.Len(t, got["atc_incident_signal_value"].GetMetric(), (1+maxEndedEvidencePerService)*(len(testSignals)+1))
	assert.Len(t, got["atc_incident_info"].GetMetric(), 41, "the incident list is not cut")
}

func TestEvidenceTextHasNoLiterals(t *testing.T) {
	m, now := setup(t)
	long := "SELECT `" + strings.Repeat("é", 300) + "` FROM `t`"
	m.IncidentStarted("db1", detect.Event{Kind: detect.EventStart, ID: "db1-2", At: *now, Type: scrape.QueryPlan},
		explain.Explanation{Cause: explain.PlanRegression, Confidence: explain.Clear, Queries: []explain.Query{
			{Role: explain.Top, Digest: digestA, Text: "SELECT * FROM `users` WHERE `name` = 'alice'", Seconds: 3},
			{Role: explain.Waiter, Digest: digestB, Text: "SELECT * FROM `t` WHERE `v` = \"bob\"", Seconds: 2},
			{Role: explain.Blocker, Digest: digestB, Text: "SELECT\n  ?\t FROM   `t`", Seconds: 1},
			{Role: explain.Top, Digest: digestB, Text: long, Seconds: 1},
		}}, ratios(), 1)
	texts := make(map[string]string)
	for _, metric := range gather(t, m)["atc_incident_query_seconds"].GetMetric() {
		l := labels(metric)
		if l["id"] == "db1-2" {
			texts[l["role"]+" "+l["digest"]] = l["text"]
		}
	}
	assert.Empty(t, texts["top "+digestA], "a quoted literal withholds the text")
	assert.Empty(t, texts["waiter "+digestB])
	assert.Equal(t, "SELECT ? FROM `t`", texts["blocker "+digestB])
	assert.Equal(t, maxTextRunes, utf8.RuneCountInString(texts["top "+digestB]))
	assert.True(t, utf8.ValidString(texts["top "+digestB]))
}

// manyQueries returns more distinct statements than an incident may export.
func manyQueries() []explain.Query {
	var qs []explain.Query
	for i := range maxDigestKeys + 5 {
		qs = append(qs, explain.Query{Role: explain.Top, Digest: fmt.Sprintf("%032x", i), Text: "SELECT ?", Seconds: 1})
	}
	return qs
}

// churn starts and ends n incidents of a service, one a second, so all stay within holdEvidence.
func churn(m *Metrics, now *time.Time, name string, n int) {
	_ = m.SetService(name, "mysql", testSignals, map[string]string{"service_name": name})
	for i := range n {
		*now = now.Add(time.Second)
		id := fmt.Sprintf("%s-c%d", name, i)
		m.IncidentStarted(name, detect.Event{Kind: detect.EventStart, ID: id, At: *now, Type: scrape.Unknown},
			explain.Explanation{Cause: explain.Unknown, Confidence: explain.Unclear, Queries: manyQueries()}, ratios(), 1)
		m.IncidentEnded(name, detect.Event{Kind: detect.EventEnd, ID: id, At: *now})
	}
}

func evidenceIDs(got map[string]*dto.MetricFamily) map[string]int {
	ids := make(map[string]int)
	for _, name := range []string{"atc_incident_query_seconds", "atc_incident_signal_value"} {
		for _, metric := range got[name].GetMetric() {
			ids[labels(metric)["id"]]++
		}
	}
	return ids
}

func TestOpenIncidentEvidenceSurvivesBusyServices(t *testing.T) {
	m, now := setup(t)
	for _, name := range []string{"db2", "db3", "db4"} {
		churn(m, now, name, 10)
	}
	ids := evidenceIDs(gather(t, m))
	assert.Contains(t, ids, "db1-1", "an open incident keeps its evidence")
	perService := make(map[string]int)
	for id := range ids {
		perService[strings.Split(id, "-")[0]]++
	}
	assert.Equal(t, map[string]int{
		"db1": 1, "db2": maxEndedEvidencePerService, "db3": maxEndedEvidencePerService,
		"db4": maxEndedEvidencePerService,
	}, perService)
	assert.Contains(t, ids, "db4-c9", "the newest ended incidents keep theirs")
	assert.NotContains(t, ids, "db4-c5")
}

func TestEvidenceWorstCaseBound(t *testing.T) {
	m, now := setup(t)
	m.RemoveService("db1")
	for s := range maxServices {
		name := fmt.Sprintf("db%d", s+1)
		churn(m, now, name, 2*maxEndedEvidencePerService)
		m.IncidentStarted(name, detect.Event{Kind: detect.EventStart, ID: name + "-open", At: *now, Type: scrape.Locks},
			explain.Explanation{Cause: explain.Unknown, Confidence: explain.Unclear, Queries: manyQueries()}, ratios(), 1)
	}
	got := gather(t, m)
	ids := evidenceIDs(got)
	for s := range maxServices {
		assert.Contains(t, ids, fmt.Sprintf("db%d-open", s+1))
	}
	assert.Len(t, ids, maxServices+maxEndedEvidence)
	series := len(got["atc_incident_query_seconds"].GetMetric()) + len(got["atc_incident_signal_value"].GetMetric())
	assert.Equal(t, maxEvidenceSeries, series)
	assert.Equal(t, 528, maxEvidenceSeries)
}

func TestStartEndsStaleOpenIncident(t *testing.T) {
	m, now := setup(t)
	*now = now.Add(time.Minute)
	m.IncidentStarted("db1", detect.Event{Kind: detect.EventStart, ID: "db1-2", At: *now, Type: scrape.Disk},
		explain.Explanation{Cause: explain.Unknown, Confidence: explain.Unclear}, ratios(), 1)
	got := gather(t, m)
	require.Len(t, got["atc_incident_end_timestamp_seconds"].GetMetric(), 1)
	end := got["atc_incident_end_timestamp_seconds"].GetMetric()[0]
	assert.Equal(t, "db1-1", labels(end)["id"])
	assert.InDelta(t, float64(now.Unix()), end.GetGauge().GetValue(), 1e-9)
}

func TestRemoveServiceDropsIncidents(t *testing.T) {
	m, _ := setup(t)
	m.RemoveService("db1")
	assert.Empty(t, m.incidents)
	require.NoError(t, m.SetService("db1", "mysql", testSignals, map[string]string{"service_name": "db1"}))
	m.Observe("db1", view())
	got := gather(t, m)
	for _, name := range []string{"atc_incident_info", "atc_incident_active", "atc_incident_query_seconds", "atc_incident_signal_value"} {
		assert.NotContains(t, got, name)
	}
}

func TestIdleBlockerRowExported(t *testing.T) {
	m, now := setup(t)
	m.IncidentStarted("db1", detect.Event{Kind: detect.EventStart, ID: "db1-3", At: *now, Type: scrape.Locks},
		explain.Explanation{Cause: explain.LockContention, Confidence: explain.Likely, Queries: []explain.Query{
			{Role: explain.Blocker, Text: explain.IdleInTransaction, Seconds: 95},
			{Role: explain.Waiter, Text: explain.IdleInTransaction, Seconds: 1},
			{Role: explain.Top, Text: explain.IdleInTransaction, Seconds: 1},
			{Role: explain.Blocker, Text: "SELECT ?", Seconds: 1},
			{Role: explain.Waiter, Digest: digestB, Text: "INSERT INTO `t` VALUES (?)", Seconds: 12},
		}}, ratios(), 1)
	rows := make(map[string]float64)
	for _, metric := range gather(t, m)["atc_incident_query_seconds"].GetMetric() {
		l := labels(metric)
		if l["id"] == "db1-3" {
			rows[l["role"]+"|"+l["digest"]+"|"+l["text"]] = metric.GetGauge().GetValue()
		}
	}
	assert.Equal(t, map[string]float64{
		"blocker||idle in transaction":                      95,
		"waiter|" + digestB + "|INSERT INTO `t` VALUES (?)": 12,
	}, rows, "only the blocker may go without a digest, and only as idle in transaction")
}

func TestTargetEngineLabelIsOverridden(t *testing.T) {
	m := New(map[string]string{"mysql": "round3-cba454d"})
	require.NoError(t, m.SetService("db1", "mysql", testSignals, map[string]string{"service_name": "db1", "engine": "custom"}))
	m.Observe("db1", view())
	reg := prometheus.NewPedanticRegistry()
	require.NoError(t, reg.Register(m))
	mfs, err := reg.Gather()
	require.NoError(t, err)
	require.NotEmpty(t, mfs)
	for _, mf := range mfs {
		for _, metric := range mf.GetMetric() {
			n := 0
			for _, l := range metric.GetLabel() {
				if l.GetName() == "engine" {
					n++
					assert.Equal(t, "mysql", l.GetValue(), mf.GetName())
				}
			}
			assert.Equal(t, 1, n, mf.GetName())
		}
	}
}

func TestModelInfoPerEngine(t *testing.T) {
	m := New(map[string]string{"mysql": "round3-cba454d", "other": "v1"})
	got := make(map[string]string)
	for _, metric := range gather(t, m)["atc_model_info"].GetMetric() {
		l := labels(metric)
		got[l["engine"]] = l["version"]
		assert.Len(t, l, 2)
	}
	assert.Equal(t, map[string]string{"mysql": "round3-cba454d", "other": "v1"}, got)
}

func TestSetServiceRefusesTooManySignals(t *testing.T) {
	m := New(nil)
	err := m.SetService("db1", "wide", make([]string, maxSignals+1), map[string]string{"service_name": "db1"})
	require.Error(t, err)
	assert.Empty(t, m.services)
}
