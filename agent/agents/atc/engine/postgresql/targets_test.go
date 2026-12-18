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

package postgresql

import (
	"os"
	"slices"
	"strings"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
	"gopkg.in/yaml.v3"

	"github.com/percona/pmm/agent/agents/atc/scrape"
)

func fixture(t *testing.T) string {
	t.Helper()
	b, err := os.ReadFile("testdata/scrapecfg.yml")
	require.NoError(t, err)
	return string(b)
}

func TestTargetsPostgres(t *testing.T) {
	ts, err := New().Targets(fixture(t))
	require.NoError(t, err)
	require.Len(t, ts, 1)
	x := ts[0]
	assert.Equal(t, "lab-postgresql", x.ServiceName)
	assert.Equal(t, "00000000-0000-4000-8000-000000000013", x.AgentID)
	assert.Equal(t, x.Labels["agent_id"], x.AgentID)
	assert.Equal(t, "127.0.0.1:42003", x.Address)
	assert.Equal(t, "http", x.Scheme)
	assert.Equal(t, "/metrics", x.MetricsPath)
	assert.Equal(t, "pmm", x.Username)
	assert.NotEmpty(t, x.Password)
	assert.Equal(t, "postgres_exporter", x.Labels["agent_type"])
}

func TestTargetsBadYAML(t *testing.T) {
	_, err := targets("scrape_configs: [")
	require.Error(t, err)
	assert.Contains(t, err.Error(), "cannot parse the vmagent scrape config")
}

func TestMalformedPostgresTargetNamesTheJob(t *testing.T) {
	text := fixture(t)
	const job = "postgres_exporter_00000000-0000-4000-8000-000000000013_hr"
	for name, broken := range map[string]string{
		"no password":     strings.Replace(text, "password: REDACTED-TEST-PASSWORD\n      follow_redirects: false\n    - job_name: postgres_exporter_00000000-0000-4000-8000-000000000013_mr", "password: \"\"\n      follow_redirects: false\n    - job_name: postgres_exporter_00000000-0000-4000-8000-000000000013_mr", 1),
		"no service name": strings.Replace(text, "service_name: lab-postgresql", "service_x: lab-postgresql", 1),
		"no agent id":     strings.Replace(text, "agent_id: 00000000-0000-4000-8000-000000000013", "agent_x: 00000000-0000-4000-8000-000000000013", 1),
	} {
		t.Run(name, func(t *testing.T) {
			require.NotEqual(t, text, broken)
			_, err := targets(broken)
			require.Error(t, err)
			assert.Contains(t, err.Error(), "malformed postgres_exporter job "+job)
		})
	}
}

func TestCollectorTable(t *testing.T) {
	assert.Equal(t, map[scrape.Kind][]string{
		scrape.Locks:           {"postgres", "exporter", "custom_query.hr"},
		scrape.Connections:     {"postgres", "exporter", "custom_query.hr"},
		scrape.LongTransaction: {"postgres", "exporter", "custom_query.hr"},
		scrape.Disk:            {"postgres"},
		scrape.QueryPlan:       {"postgres", "custom_query.mr"},
		scrape.Replication:     {"postgres"},
		scrape.Memory:          {"postgres"},
		scrape.Unknown:         {"postgres", "exporter", "custom_query.hr"},
	}, collectors)
	assert.Equal(t, map[scrape.Kind]int{
		scrape.Locks: 2, scrape.Connections: 2, scrape.LongTransaction: 2, scrape.Disk: 2, scrape.QueryPlan: 10,
		scrape.Replication: 2, scrape.Memory: 10, scrape.Unknown: 5,
	}, intervalS)
	assert.Len(t, collectors, len(kinds))
}

func TestEveryCollectorIsEnabledInPMMConfig(t *testing.T) {
	var cfg struct {
		ScrapeConfigs []map[string]any `yaml:"scrape_configs"`
	}
	require.NoError(t, yaml.Unmarshal([]byte(fixture(t)), &cfg))
	var enabled []string
	for _, j := range cfg.ScrapeConfigs {
		if !strings.HasPrefix(j["job_name"].(string), "postgres_exporter") {
			continue
		}
		for _, c := range j["params"].(map[string]any)["collect[]"].([]any) {
			enabled = append(enabled, c.(string))
		}
	}
	for _, cs := range collectors {
		for _, c := range cs {
			assert.True(t, slices.Contains(enabled, c), c)
		}
	}
}
