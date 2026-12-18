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
	"fmt"

	"gopkg.in/yaml.v3"

	"github.com/percona/pmm/agent/agents/atc/scrape"
)

// collectors are the postgres_exporter collectors a burst reads per incident type; postgres is always first, and
// exporter is where PMM's postgres_exporter reports pg_stat_activity_count and pg_stat_activity_max_tx_duration.
var collectors = map[scrape.Kind][]string{
	scrape.Locks:           {"postgres", "exporter", "custom_query.hr"},
	scrape.Connections:     {"postgres", "exporter", "custom_query.hr"},
	scrape.LongTransaction: {"postgres", "exporter", "custom_query.hr"},
	scrape.Disk:            {"postgres"},
	scrape.QueryPlan:       {"postgres", "custom_query.mr"},
	scrape.Replication:     {"postgres"},
	scrape.Memory:          {"postgres"},
	scrape.Unknown:         {"postgres", "exporter", "custom_query.hr"},
}

// intervalS is the burst scrape interval per incident type, in seconds.
var intervalS = map[scrape.Kind]int{
	scrape.Locks: 2, scrape.Connections: 2, scrape.LongTransaction: 2, scrape.Disk: 2, scrape.QueryPlan: 10,
	scrape.Replication: 2, scrape.Memory: 10, scrape.Unknown: 5,
}

type basicAuth struct {
	Username string `yaml:"username"`
	Password string `yaml:"password"`
}

type staticConfig struct {
	Targets []string          `yaml:"targets"`
	Labels  map[string]string `yaml:"labels,omitempty"`
}

type sourceJob struct {
	JobName       string         `yaml:"job_name"`
	Scheme        string         `yaml:"scheme"`
	MetricsPath   string         `yaml:"metrics_path"`
	BasicAuth     *basicAuth     `yaml:"basic_auth"`
	StaticConfigs []staticConfig `yaml:"static_configs"`
}

// targets returns one Target per postgres_exporter Agent in PMM's scrape config; its hr, mr and lr jobs collapse.
func targets(scrapeCfg string) ([]scrape.Target, error) {
	var cfg struct {
		ScrapeConfigs []sourceJob `yaml:"scrape_configs"`
	}
	err := yaml.Unmarshal([]byte(scrapeCfg), &cfg)
	if err != nil {
		return nil, fmt.Errorf("cannot parse the vmagent scrape config: %w", err)
	}
	var out []scrape.Target
	seen := make(map[string]bool)
	for _, job := range cfg.ScrapeConfigs {
		for _, sc := range job.StaticConfigs {
			if sc.Labels["agent_type"] != "postgres_exporter" || len(sc.Targets) == 0 {
				continue
			}
			if job.BasicAuth == nil || job.BasicAuth.Password == "" || sc.Labels["service_name"] == "" || sc.Labels["agent_id"] == "" {
				return nil, fmt.Errorf("malformed postgres_exporter job %s: needs a basic_auth password, service_name and agent_id", job.JobName)
			}
			id := sc.Labels["agent_id"]
			if seen[id] {
				continue
			}
			seen[id] = true
			out = append(out, scrape.Target{
				AgentID:     id,
				ServiceName: sc.Labels["service_name"],
				Address:     sc.Targets[0],
				Scheme:      orDefault(job.Scheme, "http"),
				MetricsPath: orDefault(job.MetricsPath, "/metrics"),
				Username:    job.BasicAuth.Username,
				Password:    job.BasicAuth.Password,
				Labels:      sc.Labels,
			})
		}
	}
	return out, nil
}

func orDefault(v, d string) string {
	if v == "" {
		return d
	}
	return v
}
