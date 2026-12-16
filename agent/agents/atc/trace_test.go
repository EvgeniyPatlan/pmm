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
	"bytes"
	"compress/gzip"
	"encoding/json"
	"flag"
	"fmt"
	"maps"
	"math"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/common/expfmt"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql/sampler"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/config"
)

const (
	traceFile      = "testdata/trace-mysql-16d1325.json.gz"
	goldenFile     = "engine/mysql/testdata/golden-round3.json.gz"
	goldenRowCount = 3600
	goldenDiskBusy = 0.2
	goldenMaxConns = 151
	riskTolerance  = 1e-9
	// The windows were chosen against the 16d1325 recording so that each hard limit starts a capture.
	diskWindowFrom  = 2716
	diskWindowTo    = 2733
	diskWindowBusy  = 0.95
	connWindowFrom  = 100
	connWindowTo    = 104
	connWindowMax   = 15
	eventStart      = "start"
	eventEnd        = "end"
	eventRetype     = "retype"
	hardLimitPrefix = "hard limit: "
)

var update = flag.Bool("update", false, "rewrite the recorded decision trace")

var (
	engineOnly   = regexp.MustCompile(`\{engine="[^"]*"\}`)
	engineFirst  = regexp.MustCompile(`\{engine="[^"]*",`)
	engineInside = regexp.MustCompile(`,engine="[^"]*"`)
	triggerLabel = regexp.MustCompile(`,trigger="([^"]*)"`)
	versionLabel = regexp.MustCompile(`,version="[^"]*"`)
)

// maskNewLabels removes what the recorded trace has no column for: the trigger of an incident and the version of the model.
func maskNewLabels(line string) string {
	line = triggerLabel.ReplaceAllString(line, "")
	if strings.HasPrefix(line, "atc_model_info") {
		line = versionLabel.ReplaceAllString(line, "")
	}
	return line
}

// normalizeEngine drops the engine label from one exposition line, whatever its position among the labels.
func normalizeEngine(line string) string {
	line = engineOnly.ReplaceAllString(line, "")
	line = engineFirst.ReplaceAllString(line, "{")
	return engineInside.ReplaceAllString(line, "")
}

type goldenRow struct {
	T       float64    `json:"t"`
	Missing bool       `json:"missing"`
	Values  []*float64 `json:"values"`
}

type goldenFixture struct {
	Signals []string    `json:"signals"`
	Rows    []goldenRow `json:"rows"`
}

// traceSecond is what the service decided in one second of the replay.
type traceSecond struct {
	T    float64 `json:"t"`
	Fire bool    `json:"fire"`
	// Hard is derived from start reasons only, because step keeps the hard result local; Fire already includes hard limits.
	Hard    string          `json:"hard"`
	Event   string          `json:"event"`
	ID      string          `json:"id"`
	Type    string          `json:"type"`
	Reason  string          `json:"reason"`
	Risk    float64         `json:"risk"`
	Actions map[string]bool `json:"actions"`
}

type trace struct {
	Seconds    []traceSecond `json:"seconds"`
	Exposition string        `json:"exposition"`
	// Starts are the atc_policy_starts_total lines the exposition leaves out; they are not recorded.
	Starts []string `json:"-"`
	// Triggers are the trigger labels of the atc_incident_info lines, which the exposition masks.
	Triggers []string `json:"-"`
}

const startsMetric = "atc_policy_starts_total"

func goldenSamples(t *testing.T) []sample.Sample {
	t.Helper()
	f, err := os.Open(goldenFile)
	require.NoError(t, err)
	t.Cleanup(func() { _ = f.Close() })
	zr, err := gzip.NewReader(f)
	require.NoError(t, err)
	var g goldenFixture
	require.NoError(t, json.NewDecoder(zr).Decode(&g))
	require.Len(t, g.Rows, goldenRowCount)

	gauges := []string{"Threads_running", "Threads_connected", "Innodb_row_lock_current_waits"}
	out := make([]sample.Sample, 0, len(g.Rows))
	for _, row := range g.Rows {
		smp := sample.Sample{Time: row.T}
		if row.Missing {
			out = append(out, smp)
			continue
		}
		smp.Mode = sampler.ModeNormal
		db := &sampler.Status{Status: make(map[string]float64), Rates: make(map[string]*float64)}
		smp.DB = db
		smp.Host = &sample.Host{DiskBusy: new(goldenDiskBusy)}
		smp.MaxConnections = goldenMaxConns
		for i, name := range g.Signals {
			v := row.Values[i]
			switch {
			case name == "p99_ms":
				if v != nil {
					db.P99 = new(*v / 1000)
				}
			case slices.Contains(gauges, name):
				if v != nil {
					db.Status[name] = *v
				}
			default:
				db.Status[name] = 0
				db.Rates[name] = v
			}
		}
		out = append(out, smp)
	}
	for i := diskWindowFrom; i <= diskWindowTo; i++ {
		if sampler.Of(out[i]) != nil {
			out[i].Host = &sample.Host{DiskBusy: new(diskWindowBusy)}
		}
	}
	for i := connWindowFrom; i <= connWindowTo; i++ {
		if sampler.Of(out[i]) != nil {
			out[i].MaxConnections = connWindowMax
		}
	}
	return out
}

// traceExposition returns the normalized atc_* lines of c, apart from them the lines of startsMetric and the
// trigger label of each incident.
func traceExposition(t *testing.T, c prometheus.Collector) (string, []string, []string) {
	t.Helper()
	reg := prometheus.NewRegistry()
	require.NoError(t, reg.Register(c))
	mfs, err := reg.Gather()
	require.NoError(t, err)
	var buf bytes.Buffer
	enc := expfmt.NewEncoder(&buf, expfmt.NewFormat(expfmt.TypeTextPlain))
	for _, mf := range mfs {
		require.NoError(t, enc.Encode(mf))
	}
	var lines, starts, triggers []string
	for line := range strings.SplitSeq(buf.String(), "\n") {
		switch {
		case strings.HasPrefix(line, startsMetric):
			starts = append(starts, normalizeEngine(line))
		case strings.Contains(line, `policy="assist"`):
		case strings.HasPrefix(line, "atc_"):
			if strings.HasPrefix(line, "atc_incident_info") {
				triggers = append(triggers, triggerLabel.FindStringSubmatch(line)[1])
			}
			lines = append(lines, maskNewLabels(normalizeEngine(line)))
		}
	}
	slices.Sort(lines)
	return strings.Join(lines, "\n"), starts, triggers
}

// traceEvent names what happened to the open capture between two steps: its kind, the incident type and reason it carries and its id.
func traceEvent(prev, cur *detect.Event) (string, string, string, string) {
	switch {
	case prev == nil && cur != nil, prev != nil && cur != nil && prev.ID != cur.ID:
		return eventStart, string(cur.Type), cur.Reason, cur.ID
	case prev != nil && cur == nil:
		return eventEnd, string(prev.Type), "", prev.ID
	case prev != nil && cur != nil && prev.Type != cur.Type:
		reason := ""
		if prev.Reason != cur.Reason {
			reason = cur.Reason
		}
		return eventRetype, string(cur.Type), reason, cur.ID
	}
	return "", "", "", ""
}

// normalizeID turns a capture id "<service>-<unix>" into the seconds since the first sample.
func normalizeID(id string, first int64) string {
	if id == "" {
		return ""
	}
	n := strings.LastIndex(id, "-")
	unix, err := strconv.ParseInt(id[n+1:], 10, 64)
	if err != nil {
		return id
	}
	return fmt.Sprintf("+%ds", unix-first)
}

// hardOf returns the hard limit named by a start reason, or "" for any other reason.
func hardOf(reason string) string {
	hard, ok := strings.CutPrefix(reason, hardLimitPrefix)
	if !ok {
		return ""
	}
	return hard
}

// recordMySQLTrace replays samples through one shadow-mode service and records each second.
func round3Model(t *testing.T) detect.Model {
	t.Helper()
	data, err := os.ReadFile("engine/mysql/testdata/classifier_mysql_round3.json")
	require.NoError(t, err)
	model, err := detect.LoadModel(data, "mysql", mysql.New().Signals())
	require.NoError(t, err)
	return model
}

func recordMySQLTrace(t *testing.T, samples []sample.Sample) trace {
	t.Helper()
	idx := 0
	// The frozen trace was recorded with the round-3 weights and shadow cut; round 4 ships a different shadow cut,
	// so the trace replays the round-3 file kept in testdata.
	h := newHarness(t, config.ATCModeShadow)
	h.d.engines[0] = testEngine{Engine: modelEngine{Engine: mysql.New(), model: round3Model(t), built: new([]detect.RuleParams)}, h: h}
	st := newStepperOn(t, h, func(float64) sample.Sample { return samples[idx] })
	var tr trace
	for i := range samples {
		idx = i
		var prev *detect.Event
		if st.s.capture != nil {
			c := *st.s.capture
			prev = &c
		}
		st.at(t, i)
		event, typ, reason, id := traceEvent(prev, st.s.capture)
		actions := maps.Clone(st.s.view.Actions)
		// The recorded seconds carry the rules and classifier actions only; the assist action is masked.
		delete(actions, "assist")
		tr.Seconds = append(tr.Seconds, traceSecond{
			T: samples[i].Time, Fire: actions["rules"], Hard: hardOf(reason), Event: event, ID: normalizeID(id, st.t0.Unix()), Type: typ, Reason: reason,
			Risk: st.s.view.Risk, Actions: actions,
		})
	}
	tr.Exposition, tr.Starts, tr.Triggers = traceExposition(t, st.m.metrics)
	return tr
}

func writeTrace(t *testing.T, tr trace) {
	t.Helper()
	f, err := os.Create(traceFile)
	require.NoError(t, err)
	zw, err := gzip.NewWriterLevel(f, gzip.BestCompression)
	require.NoError(t, err)
	require.NoError(t, json.NewEncoder(zw).Encode(tr))
	require.NoError(t, zw.Close())
	require.NoError(t, f.Close())
}

func readTrace(t *testing.T) trace {
	t.Helper()
	f, err := os.Open(traceFile)
	require.NoError(t, err)
	t.Cleanup(func() { _ = f.Close() })
	zr, err := gzip.NewReader(f)
	require.NoError(t, err)
	var tr trace
	require.NoError(t, json.NewDecoder(zr).Decode(&tr))
	return tr
}

func TestMySQLTrace(t *testing.T) {
	got := recordMySQLTrace(t, goldenSamples(t))
	require.Len(t, got.Seconds, goldenRowCount)

	fires, starts, hardDisk, hardConns := 0, 0, 0, 0
	for _, s := range got.Seconds {
		if s.Fire {
			fires++
		}
		if s.Event == eventStart {
			starts++
		}
		if s.Event == eventStart && s.Reason == hardLimitPrefix+mysql.HardDisk {
			hardDisk++
		}
		if s.Event == eventStart && s.Reason == hardLimitPrefix+mysql.HardConnections {
			hardConns++
		}
	}
	t.Logf("seconds fired: %d, start events: %d", fires, starts)
	require.Positive(t, fires, "the trace has no firing second")
	require.Positive(t, starts, "the trace has no start event")
	require.Positive(t, hardDisk, "no capture started by the disk hard limit")
	require.Positive(t, hardConns, "no capture started by the connections hard limit")

	if *update {
		writeTrace(t, got)
		return
	}
	want := readTrace(t)
	require.Len(t, got.Seconds, len(want.Seconds))
	diffs, first := 0, -1
	for i, w := range want.Seconds {
		if !sameSecond(w, got.Seconds[i]) {
			if first < 0 {
				first = i
			}
			diffs++
		}
	}
	if diffs > 0 {
		require.Failf(t, "decision trace differs", "%d seconds differ; first is second %d\nwant %+v\ngot  %+v",
			diffs, first, want.Seconds[first], got.Seconds[first])
	}
	assert.Equal(t, want.Exposition, got.Exposition)
}

// sameSecond compares two recorded seconds, the risk within its tolerance.
func sameSecond(w, g traceSecond) bool {
	return w.T == g.T && w.Fire == g.Fire && w.Hard == g.Hard && w.Event == g.Event && w.ID == g.ID &&
		w.Type == g.Type && w.Reason == g.Reason && maps.Equal(w.Actions, g.Actions) &&
		math.Abs(w.Risk-g.Risk) <= riskTolerance
}

// TestTraceStartsCounter checks the rules counter against the 0 to 1 edges of the rules action in the trace; captures
// merge fire runs, so it is not the number of start events.
func TestTraceStartsCounter(t *testing.T) {
	got := recordMySQLTrace(t, goldenSamples(t))
	edges, prev := 0, false
	for _, s := range got.Seconds {
		if s.Fire && !prev {
			edges++
		}
		prev = s.Fire
	}
	require.Positive(t, edges)
	var rules string
	for _, line := range got.Starts {
		if strings.Contains(line, `policy="rules"`) {
			rules = line
		}
	}
	require.NotEmpty(t, rules, "no rules series in %v", got.Starts)
	assert.True(t, strings.HasSuffix(rules, " "+strconv.Itoa(edges)), "want %d edges in %s", edges, rules)
}

// TestTraceTriggerIsRules checks that every incident the rules trace opens was started by the rules.
func TestTraceTriggerIsRules(t *testing.T) {
	got := recordMySQLTrace(t, goldenSamples(t))
	require.NotEmpty(t, got.Triggers)
	for _, trigger := range got.Triggers {
		assert.Equal(t, "rules", trigger)
	}
}

func TestNormalizeEngine(t *testing.T) {
	for in, want := range map[string]string{
		`atc_x{engine="mysql"} 1`:                `atc_x 1`,
		`atc_x{engine="mysql",type="x"} 1`:       `atc_x{type="x"} 1`,
		`atc_x{a="1",engine="mysql",type="x"} 1`: `atc_x{a="1",type="x"} 1`,
		`atc_x{a="1",type="x",engine="mysql"} 1`: `atc_x{a="1",type="x"} 1`,
		`atc_x{a="1",type="x"} 1`:                `atc_x{a="1",type="x"} 1`,
		`atc_x{engine="mysql",id="db1-1"} 2`:     `atc_x{id="db1-1"} 2`,
	} {
		assert.Equal(t, want, normalizeEngine(in), in)
	}
}
