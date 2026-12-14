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
	"os"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/common/expfmt"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/sampler"
	"github.com/percona/pmm/agent/config"
)

const (
	traceFile       = "testdata/trace-mysql-16d1325.json.gz"
	goldenFile      = "detect/testdata/golden-round3.json.gz"
	goldenRowCount  = 3600
	goldenDiskBusy  = 0.2
	goldenMaxConns  = 151
	riskTolerance   = 1e-9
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

var engineLabel = regexp.MustCompile(`,?engine="[^"]*"`)

type goldenRow struct {
	T       float64    `json:"t"`
	Missing bool       `json:"missing"`
	Values  []*float64 `json:"values"`
}

type goldenFixture struct {
	Signals []string    `json:"signals"`
	Rows    []goldenRow `json:"rows"`
}

type traceSecond struct {
	T       float64         `json:"t"`
	Fire    bool            `json:"fire"`
	Hard    string          `json:"hard"`
	Event   string          `json:"event"`
	Type    string          `json:"type"`
	Reason  string          `json:"reason"`
	Risk    float64         `json:"risk"`
	Actions map[string]bool `json:"actions"`
}

type trace struct {
	Seconds    []traceSecond `json:"seconds"`
	Exposition string        `json:"exposition"`
}

func goldenSamples(t *testing.T) []sampler.Sample {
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
	out := make([]sampler.Sample, 0, len(g.Rows))
	for _, row := range g.Rows {
		smp := sampler.Sample{Time: row.T}
		if row.Missing {
			out = append(out, smp)
			continue
		}
		smp.Mode = sampler.ModeNormal
		smp.Status = make(map[string]float64)
		smp.Rates = make(map[string]*float64)
		smp.Host = &sampler.Host{DiskBusy: new(goldenDiskBusy)}
		smp.MaxConnections = goldenMaxConns
		for i, name := range g.Signals {
			v := row.Values[i]
			switch {
			case name == "p99_ms":
				if v != nil {
					smp.P99 = new(*v / 1000)
				}
			case slices.Contains(gauges, name):
				if v != nil {
					smp.Status[name] = *v
				}
			default:
				smp.Status[name] = 0
				smp.Rates[name] = v
			}
		}
		out = append(out, smp)
	}
	for i := diskWindowFrom; i <= diskWindowTo; i++ {
		out[i].Host = &sampler.Host{DiskBusy: new(diskWindowBusy)}
	}
	for i := connWindowFrom; i <= connWindowTo; i++ {
		out[i].MaxConnections = connWindowMax
	}
	return out
}

func traceExposition(t *testing.T, c prometheus.Collector) string {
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
	var lines []string
	for line := range strings.SplitSeq(buf.String(), "\n") {
		if !strings.HasPrefix(line, "atc_") {
			continue
		}
		lines = append(lines, engineLabel.ReplaceAllString(line, ""))
	}
	slices.Sort(lines)
	return strings.Join(lines, "\n")
}

func traceEvent(prev, cur *detect.Event) (string, string, string) {
	switch {
	case prev == nil && cur != nil, prev != nil && cur != nil && prev.ID != cur.ID:
		return eventStart, string(cur.Type), cur.Reason
	case prev != nil && cur == nil:
		return eventEnd, "", ""
	case prev != nil && cur != nil && prev.Type != cur.Type:
		return eventRetype, string(cur.Type), ""
	}
	return "", "", ""
}

func hardOf(reason string) string {
	hard, ok := strings.CutPrefix(reason, hardLimitPrefix)
	if !ok {
		return ""
	}
	return hard
}

func recordMySQLTrace(t *testing.T, samples []sampler.Sample) trace {
	t.Helper()
	idx := 0
	st := newStepper(t, config.ATCModeShadow, func(float64) sampler.Sample { return samples[idx] })
	var tr trace
	for i := range samples {
		idx = i
		var prev *detect.Event
		if st.s.capture != nil {
			c := *st.s.capture
			prev = &c
		}
		st.at(t, i)
		event, typ, reason := traceEvent(prev, st.s.capture)
		actions := make(map[string]bool, len(st.s.view.Actions))
		for k, v := range st.s.view.Actions {
			actions[k] = v
		}
		tr.Seconds = append(tr.Seconds, traceSecond{
			T: samples[i].Time, Fire: actions["rules"], Hard: hardOf(reason), Event: event, Type: typ, Reason: reason,
			Risk: st.s.view.Risk, Actions: actions,
		})
	}
	tr.Exposition = traceExposition(t, st.m.metrics)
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
		if s.Event == eventStart && s.Reason == hardLimitPrefix+detect.HardDisk {
			hardDisk++
		}
		if s.Event == eventStart && s.Reason == hardLimitPrefix+detect.HardConnections {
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
	for i, w := range want.Seconds {
		g := got.Seconds[i]
		assert.Equal(t, w.Fire, g.Fire, "second %d fire", i)
		assert.Equal(t, w.Hard, g.Hard, "second %d hard", i)
		assert.Equal(t, w.Event, g.Event, "second %d event", i)
		assert.Equal(t, w.Type, g.Type, "second %d type", i)
		assert.Equal(t, w.Reason, g.Reason, "second %d reason", i)
		assert.Equal(t, w.Actions, g.Actions, "second %d actions", i)
		assert.InDelta(t, w.Risk, g.Risk, riskTolerance, "second %d risk", i)
	}
	assert.Equal(t, want.Exposition, got.Exposition)
}
