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
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

const exportersConfig = `scrape_configs:
  - job_name: a_exporter_1_hr
    basic_auth: {username: pmm, password: secret}
    static_configs:
      - targets: ["127.0.0.1:42001"]
        labels: {agent_id: "1", agent_type: a_exporter, service_name: s1}
  - job_name: a_exporter_1_mr
    scheme: https
    metrics_path: /m
    basic_auth: {username: pmm, password: secret}
    static_configs:
      - targets: ["127.0.0.1:42001"]
        labels: {agent_id: "1", agent_type: a_exporter, service_name: s1}
  - job_name: b_exporter_2_hr
    static_configs:
      - targets: ["127.0.0.1:42002"]
        labels: {agent_id: "2", agent_type: b_exporter, service_name: s2}
  - job_name: a_exporter_3_hr
    static_configs:
      - targets: []
        labels: {agent_type: a_exporter}
`

func TestExporterTargetsCollapseJobsAndIgnoreOtherTypes(t *testing.T) {
	ts, err := ExporterTargets(exportersConfig, "a_exporter")
	require.NoError(t, err)
	require.Len(t, ts, 1)
	assert.Equal(t, Target{
		AgentID: "1", ServiceName: "s1", Address: "127.0.0.1:42001", Scheme: "http", MetricsPath: "/metrics",
		Username: "pmm", Password: "secret", Labels: map[string]string{"agent_id": "1", "agent_type": "a_exporter", "service_name": "s1"},
	}, ts[0])
}

func TestExporterTargetsMalformedJobNamesTypeAndJob(t *testing.T) {
	_, err := ExporterTargets(exportersConfig, "b_exporter")
	require.EqualError(t, err, "malformed b_exporter job b_exporter_2_hr: needs a basic_auth password, service_name and agent_id")
}

func TestExporterTargetsBadYAML(t *testing.T) {
	_, err := ExporterTargets("scrape_configs: [", "a_exporter")
	require.Error(t, err)
	assert.Contains(t, err.Error(), "cannot parse the vmagent scrape config")
}

func TestExporterTargetsNone(t *testing.T) {
	ts, err := ExporterTargets(exportersConfig, "c_exporter")
	require.NoError(t, err)
	assert.Empty(t, ts)
}
