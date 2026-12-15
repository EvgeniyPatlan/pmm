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

package mysql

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
	b, err := os.ReadFile("../../scrape/testdata/vmagentscrapecfg.yml")
	require.NoError(t, err)
	return string(b)
}

func target(t *testing.T) scrape.Target {
	t.Helper()
	ts, err := targets(fixture(t))
	require.NoError(t, err)
	require.Len(t, ts, 1)
	return ts[0]
}

func TestOneTargetPerMySQLService(t *testing.T) {
	ts, err := targets(fixture(t))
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

func TestMalformedMySQLTargetNamesTheJob(t *testing.T) {
	text := fixture(t)
	noPassword := strings.Replace(text, "password: REDACTED-TEST-PASSWORD", "password: \"\"", 1)
	_, err := targets(noPassword)
	require.Error(t, err)
	assert.Contains(t, err.Error(), "mysqld_exporter_00000000-0000-4000-8000-000000000003_hr")

	noName := strings.Replace(text, "service_name: lab-mysql", "service_x: lab-mysql", 1)
	_, err = targets(noName)
	require.Error(t, err)
	assert.Contains(t, err.Error(), "mysqld_exporter_00000000-0000-4000-8000-000000000003_hr")
}

func TestCollectorTableMatchesSpec(t *testing.T) {
	assert.Equal(t, map[scrape.Kind][]string{
		scrape.Locks:       {"global_status", "info_schema.processlist", "engine_innodb_status", "perf_schema.eventswaits"},
		scrape.Connections: {"global_status", "info_schema.processlist"},
		scrape.Disk:        {"global_status", "perf_schema.file_events", "perf_schema.eventswaits", "engine_innodb_status"},
		scrape.QueryPlan:   {"global_status", "perf_schema.eventsstatements"},
		scrape.Replication: {"global_status", "slave_status"},
		scrape.Memory:      {"global_status", "perf_schema.memory_events"},
		scrape.Unknown:     {"global_status", "info_schema.processlist", "engine_innodb_status"},
	}, collectors)
	assert.Len(t, collectors, len(scrape.Kinds))
	for _, k := range scrape.Kinds {
		require.Contains(t, collectors, k)
		assert.Equal(t, "global_status", collectors[k][0])
		for _, c := range collectors[k] {
			assert.False(t, strings.HasPrefix(c, "custom_query"))
		}
	}
	assert.Equal(t, map[scrape.Kind]int{
		scrape.Locks: 2, scrape.Connections: 2, scrape.Disk: 2, scrape.QueryPlan: 10, scrape.Replication: 2,
		scrape.Memory: 10, scrape.Unknown: 5,
	}, intervalS)
}

func TestEveryCollectorIsEnabledInTheRealConfig(t *testing.T) {
	var cfg struct {
		ScrapeConfigs []map[string]any `yaml:"scrape_configs"`
	}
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
	for _, cs := range collectors {
		for _, c := range cs {
			assert.True(t, slices.Contains(enabled, c), c)
		}
	}
}
