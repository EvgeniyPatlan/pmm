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

package scrape

import (
	"os"
	"regexp"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
	"gopkg.in/yaml.v3"
)

// lockCollectors and allowedCollectors are a burst's collectors as the MySQL engine sets them for a lock incident.
var (
	lockCollectors    = []string{"global_status", "info_schema.processlist", "engine_innodb_status", "perf_schema.eventswaits"}
	allowedCollectors = []string{
		"global_status", "info_schema.processlist", "engine_innodb_status", "perf_schema.eventswaits",
		"perf_schema.file_events", "perf_schema.eventsstatements", "slave_status", "perf_schema.memory_events",
	}
)

func fixture(t *testing.T) string {
	t.Helper()
	b, err := os.ReadFile("testdata/vmagentscrapecfg.yml")
	require.NoError(t, err)
	return string(b)
}

func target() Target {
	return Target{
		AgentID: "00000000-0000-4000-8000-000000000003", ServiceName: "lab-mysql", Address: "127.0.0.1:42002",
		Scheme: "http", MetricsPath: "/metrics", Username: "pmm", Password: "REDACTED-TEST-PASSWORD",
		Labels: map[string]string{
			"agent_id": "00000000-0000-4000-8000-000000000003", "agent_type": "mysqld_exporter",
			"node_name": "lab-client", "service_name": "lab-mysql",
		},
	}
}

func lockJob(x Target) *Job {
	return &Job{Target: x, Kind: Locks, Collectors: lockCollectors, IntervalS: 2, Allowed: allowedCollectors}
}

type rendered struct {
	ScrapeConfigs []map[string]any `yaml:"scrape_configs"`
}

func render(t *testing.T, job *Job) map[string]any {
	t.Helper()
	text, err := RenderConfig(job, SelfJob{Address: "127.0.0.1:42500"})
	require.NoError(t, err)
	var r rendered
	require.NoError(t, yaml.Unmarshal([]byte(text), &r))
	for _, j := range r.ScrapeConfigs {
		if j["job_name"] == "atc_burst" {
			return j
		}
	}
	t.Fatal("no atc_burst job")
	return nil
}

func TestFixtureHoldsNoRealSecret(t *testing.T) {
	text := fixture(t)
	uuid := regexp.MustCompile(`[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}`)
	fake := regexp.MustCompile(`^00000000-0000-4000-8000-0000000000[0-9a-f]{2}$`)
	for _, u := range uuid.FindAllString(text, -1) {
		assert.Regexp(t, fake, u)
	}
	assert.NotRegexp(t, `\b[0-9a-f]{32}\b`, text)
	pw := regexp.MustCompile(`password:\s*(\S+)`).FindAllStringSubmatch(text, -1)
	require.NotEmpty(t, pw)
	for _, m := range pw {
		assert.Equal(t, "REDACTED-TEST-PASSWORD", m[1])
	}
}

func TestBurstJobKeepsIdentityAndChangesJob(t *testing.T) {
	job := render(t, lockJob(target()))
	assert.Equal(t, "2s", job["scrape_interval"])
	assert.Equal(t, true, job["no_stale_markers"])
	collect := job["params"].(map[string]any)["collect[]"].([]any)
	assert.Equal(t, "global_status", collect[0])
	labels := job["static_configs"].([]any)[0].(map[string]any)["labels"].(map[string]any)
	assert.Equal(t, "lab-mysql", labels["service_name"])
}

func TestBurstJobCarriesAuthAndTarget(t *testing.T) {
	x := target()
	job := render(t, lockJob(x))
	assert.Equal(t, map[string]any{"username": x.Username, "password": x.Password}, job["basic_auth"])
	assert.Equal(t, []any{x.Address}, job["static_configs"].([]any)[0].(map[string]any)["targets"])
	assert.Equal(t, "/metrics", job["metrics_path"])
	assert.Equal(t, false, job["honor_timestamps"])
}

func TestHTTPSTargetSetsTLS(t *testing.T) {
	x := target()
	x.Scheme = "https"
	job := render(t, lockJob(x))
	assert.Equal(t, "https", job["scheme"])
	assert.Equal(t, map[string]any{"insecure_skip_verify": true}, job["tls_config"])
}

func TestUnsafeCollectorsRejected(t *testing.T) {
	for _, bad := range [][]string{
		{},
		{"custom_query.hr"},
		{"processlist"},
		{"global_status", "nonsense"},
		{"global_status", "info_schema.tables"},
		{"info_schema.processlist"},
		{"global_status", "custom_query.hr"},
	} {
		require.Error(t, check(bad, 2, allowedCollectors), "%v", bad)
	}
	require.Error(t, check(lockCollectors, 2, nil), "an engine with no allowed collectors")
	require.NoError(t, check(lockCollectors, 2, allowedCollectors))
}

func TestIntervalBelowTwoSecondsRejected(t *testing.T) {
	assert.Error(t, check(lockCollectors, 1, allowedCollectors))
}

func TestRenderRejectsJobWithoutCollectors(t *testing.T) {
	_, err := RenderConfig(&Job{Target: target(), Kind: "custom", IntervalS: 2, Allowed: allowedCollectors}, SelfJob{Address: "127.0.0.1:1"})
	assert.Error(t, err)
}

func TestRenderChecksTheJobAgainstItsAllowedCollectors(t *testing.T) {
	job := lockJob(target())
	job.Allowed = []string{"global_status", "info_schema.processlist"}
	_, err := RenderConfig(job, SelfJob{Address: "127.0.0.1:1"})
	require.Error(t, err)
	assert.Contains(t, err.Error(), "engine_innodb_status")
}

func TestRelabelRenamesBurstAndAgentSeries(t *testing.T) {
	var rules []map[string]any
	require.NoError(t, yaml.Unmarshal([]byte(RelabelConfig), &rules))
	var repl []string
	for _, r := range rules {
		repl = append(repl, r["replacement"].(string))
	}
	assert.Equal(t, []string{"atc_burst_$1", "atc_agent_$1"}, repl)
}

func TestRenderSelfJobAlwaysPresent(t *testing.T) {
	text, err := RenderConfig(nil, SelfJob{Address: "127.0.0.1:42500"})
	require.NoError(t, err)
	var r rendered
	require.NoError(t, yaml.Unmarshal([]byte(text), &r))
	require.Len(t, r.ScrapeConfigs, 1)
	self := r.ScrapeConfigs[0]
	assert.Equal(t, "atc_agent", self["job_name"])
	assert.Equal(t, "5s", self["scrape_interval"])
	assert.Equal(t, true, self["honor_labels"])
	assert.Equal(t, []any{"127.0.0.1:42500"}, self["static_configs"].([]any)[0].(map[string]any)["targets"])
}
