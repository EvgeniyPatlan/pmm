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

package scrape

import (
	"os"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
	"gopkg.in/yaml.v3"
)

func fixture(t *testing.T) string {
	t.Helper()
	b, err := os.ReadFile("testdata/vmagentscrapecfg.yml")
	require.NoError(t, err)
	return string(b)
}

func target(t *testing.T) Target {
	t.Helper()
	ts, err := MySQLTargets(fixture(t))
	require.NoError(t, err)
	require.Len(t, ts, 1)
	return ts[0]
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

func TestOneTargetPerMySQLService(t *testing.T) {
	ts, err := MySQLTargets(fixture(t))
	require.NoError(t, err)
	names := make([]string, 0, len(ts))
	for _, x := range ts {
		names = append(names, x.ServiceName)
	}
	assert.Equal(t, []string{"lab-mysql"}, names)
}

func TestTargetCarriesAddressAuthAndIdentity(t *testing.T) {
	x := target(t)
	assert.Equal(t, "127.0.0.1:42002", x.Address)
	assert.Equal(t, "http", x.Scheme)
	assert.Equal(t, "/metrics", x.MetricsPath)
	assert.Equal(t, "pmm", x.Username)
	assert.NotEmpty(t, x.Password)
	assert.Equal(t, "mysqld_exporter", x.Labels["agent_type"])
	assert.Contains(t, x.Labels, "service_name")
	assert.Contains(t, x.Labels, "node_name")
}

func TestTargetsKeyedByAgentID(t *testing.T) {
	x := target(t)
	assert.Equal(t, x.Labels["agent_id"], x.AgentID)
	assert.Equal(t, "00000000-0000-4000-8000-000000000003", x.AgentID)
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

func TestMalformedMySQLTargetNamesTheJob(t *testing.T) {
	text := fixture(t)
	noPassword := strings.Replace(text, "password: REDACTED-TEST-PASSWORD", "password: \"\"", 1)
	_, err := MySQLTargets(noPassword)
	require.Error(t, err)
	assert.Contains(t, err.Error(), "mysqld_exporter_00000000-0000-4000-8000-000000000003_hr")

	noName := strings.Replace(text, "service_name: lab-mysql", "service_x: lab-mysql", 1)
	_, err = MySQLTargets(noName)
	require.Error(t, err)
	assert.Contains(t, err.Error(), "mysqld_exporter_00000000-0000-4000-8000-000000000003_hr")
}

func TestBurstJobKeepsIdentityAndChangesJob(t *testing.T) {
	job := render(t, &Job{Target: target(t), Kind: Locks})
	assert.Equal(t, "2s", job["scrape_interval"])
	assert.Equal(t, true, job["no_stale_markers"])
	collect := job["params"].(map[string]any)["collect[]"].([]any)
	assert.Equal(t, "global_status", collect[0])
	labels := job["static_configs"].([]any)[0].(map[string]any)["labels"].(map[string]any)
	assert.Equal(t, "lab-mysql", labels["service_name"])
}

func TestBurstJobCarriesAuthAndTarget(t *testing.T) {
	x := target(t)
	job := render(t, &Job{Target: x, Kind: Locks})
	assert.Equal(t, map[string]any{"username": x.Username, "password": x.Password}, job["basic_auth"])
	assert.Equal(t, []any{x.Address}, job["static_configs"].([]any)[0].(map[string]any)["targets"])
	assert.Equal(t, "/metrics", job["metrics_path"])
	assert.Equal(t, false, job["honor_timestamps"])
}

func TestHTTPSTargetSetsTLS(t *testing.T) {
	x := target(t)
	x.Scheme = "https"
	job := render(t, &Job{Target: x, Kind: Locks})
	assert.Equal(t, "https", job["scheme"])
	assert.Equal(t, map[string]any{"insecure_skip_verify": true}, job["tls_config"])
}

func TestCollectorTableMatchesSpec(t *testing.T) {
	assert.Equal(t, []string{"global_status", "info_schema.processlist", "engine_innodb_status", "perf_schema.eventswaits"}, Collectors[Locks])
	kinds := []Kind{Locks, Connections, Disk, QueryPlan, Replication, Memory, Unknown}
	assert.Len(t, Collectors, len(kinds))
	for _, k := range kinds {
		require.Contains(t, Collectors, k)
		assert.Equal(t, "global_status", Collectors[k][0])
		for _, c := range Collectors[k] {
			assert.False(t, strings.HasPrefix(c, "custom_query"))
		}
	}
	assert.Equal(t, map[Kind]int{Locks: 2, Connections: 2, Disk: 2, QueryPlan: 10, Replication: 2, Memory: 10, Unknown: 5}, IntervalS)
}

func TestEveryCollectorIsEnabledInTheRealConfig(t *testing.T) {
	var cfg rendered
	require.NoError(t, yaml.Unmarshal([]byte(fixture(t)), &cfg))
	var enabled []string
	for _, j := range cfg.ScrapeConfigs {
		if !strings.HasPrefix(j["job_name"].(string), "mysqld_exporter") {
			continue
		}
		for _, c := range j["params"].(map[string]any)["collect[]"].([]any) {
			enabled = append(enabled, c.(string))
		}
	}
	for _, cs := range Collectors {
		for _, c := range cs {
			assert.True(t, slices.Contains(enabled, c), c)
		}
	}
}

func TestUnsafeCollectorsRejected(t *testing.T) {
	for _, bad := range [][]string{
		{}, {"custom_query.hr"}, {"processlist"}, {"global_status", "nonsense"},
		{"global_status", "info_schema.tables"}, {"info_schema.processlist"}, {"global_status", "custom_query.hr"},
	} {
		assert.Error(t, check(bad, 2), "%v", bad)
	}
}

func TestIntervalBelowTwoSecondsRejected(t *testing.T) {
	assert.Error(t, check(Collectors[Locks], 1))
}

func TestRenderRejectsUnknownKind(t *testing.T) {
	_, err := RenderConfig(&Job{Target: target(t), Kind: "custom"}, SelfJob{Address: "127.0.0.1:1"})
	assert.Error(t, err)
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
