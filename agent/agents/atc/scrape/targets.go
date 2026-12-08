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

// Package scrape reads PMM's vmagent scrape config and renders the burst vmagent's own config.
package scrape

import (
	"errors"
	"fmt"
	"slices"

	"gopkg.in/yaml.v3"
)

// Kind is an incident type; it chooses the burst collectors and interval (spec 7.6).
type Kind string

// Incident types.
const (
	Locks       Kind = "locks"
	Connections Kind = "connections"
	Disk        Kind = "disk"
	QueryPlan   Kind = "query plan"
	Replication Kind = "replication"
	Memory      Kind = "memory"
	Unknown     Kind = "unknown"
)

// Collectors are the mysqld_exporter collectors a burst reads per incident type; global_status is always first.
var Collectors = map[Kind][]string{
	Locks:       {"global_status", "info_schema.processlist", "engine_innodb_status", "perf_schema.eventswaits"},
	Connections: {"global_status", "info_schema.processlist"},
	Disk:        {"global_status", "perf_schema.file_events", "perf_schema.eventswaits", "engine_innodb_status"},
	QueryPlan:   {"global_status", "perf_schema.eventsstatements"},
	Replication: {"global_status", "slave_status"},
	Memory:      {"global_status", "perf_schema.memory_events"},
	Unknown:     {"global_status", "info_schema.processlist", "engine_innodb_status"},
}

// IntervalS is the burst scrape interval per incident type, in seconds.
var IntervalS = map[Kind]int{Locks: 2, Connections: 2, Disk: 2, QueryPlan: 10, Replication: 2, Memory: 10, Unknown: 5}

const minIntervalS = 2

// Target is one MySQL exporter as PMM's vmagent scrapes it.
type Target struct {
	AgentID     string
	ServiceName string
	Address     string
	Scheme      string
	MetricsPath string
	Username    string
	Password    string
	Labels      map[string]string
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

// MySQLTargets returns one Target per mysqld_exporter Agent in PMM's scrape config; its hr, mr and lr jobs collapse.
func MySQLTargets(scrapeCfg string) ([]Target, error) {
	var cfg struct {
		ScrapeConfigs []sourceJob `yaml:"scrape_configs"`
	}
	err := yaml.Unmarshal([]byte(scrapeCfg), &cfg)
	if err != nil {
		return nil, fmt.Errorf("cannot parse the vmagent scrape config: %w", err)
	}
	var out []Target
	seen := make(map[string]bool)
	for _, job := range cfg.ScrapeConfigs {
		for _, sc := range job.StaticConfigs {
			if sc.Labels["agent_type"] != "mysqld_exporter" || len(sc.Targets) == 0 {
				continue
			}
			if job.BasicAuth == nil || job.BasicAuth.Password == "" || sc.Labels["service_name"] == "" || sc.Labels["agent_id"] == "" {
				return nil, fmt.Errorf("malformed mysqld_exporter job %s: needs a basic_auth password, service_name and agent_id", job.JobName)
			}
			id := sc.Labels["agent_id"]
			if seen[id] {
				continue
			}
			seen[id] = true
			out = append(out, Target{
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

func check(collectors []string, intervalS int) error {
	if intervalS < minIntervalS {
		return fmt.Errorf("interval %ds is below the %ds minimum", intervalS, minIntervalS)
	}
	if len(collectors) == 0 || collectors[0] != "global_status" {
		return errors.New("global_status must be the first collector")
	}
	for _, c := range collectors {
		allowed := false
		for _, cs := range Collectors {
			if slices.Contains(cs, c) {
				allowed = true
				break
			}
		}
		if !allowed {
			return fmt.Errorf("collector %s is not allowed in a burst", c)
		}
	}
	return nil
}
