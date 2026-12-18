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

// Package scrape holds the exporter targets and incident types and renders the burst vmagent's own config.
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
	Locks           Kind = "locks"
	Connections     Kind = "connections"
	Disk            Kind = "disk"
	QueryPlan       Kind = "query plan"
	Replication     Kind = "replication"
	Memory          Kind = "memory"
	Unknown         Kind = "unknown"
	LongTransaction Kind = "long transaction"
)

// Kinds are the MySQL incident types.
var Kinds = []Kind{Locks, Connections, Disk, QueryPlan, Replication, Memory, Unknown}

const minIntervalS = 2

// Target is one exporter as PMM's vmagent scrapes it.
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

// check accepts collectors that start with allowed[0], are all in allowed, and an interval of at least minIntervalS.
func check(collectors []string, intervalS int, allowed []string) error {
	if intervalS < minIntervalS {
		return fmt.Errorf("interval %ds is below the %ds minimum", intervalS, minIntervalS)
	}
	if len(allowed) == 0 {
		return errors.New("the engine allows no burst collectors")
	}
	if len(collectors) == 0 || collectors[0] != allowed[0] {
		return fmt.Errorf("%s must be the first collector", allowed[0])
	}
	for _, c := range collectors {
		if !slices.Contains(allowed, c) {
			return fmt.Errorf("collector %s is not allowed in a burst", c)
		}
	}
	return nil
}

type sourceJob struct {
	JobName       string         `yaml:"job_name"`
	Scheme        string         `yaml:"scheme"`
	MetricsPath   string         `yaml:"metrics_path"`
	BasicAuth     *basicAuth     `yaml:"basic_auth"`
	StaticConfigs []staticConfig `yaml:"static_configs"`
}

// ExporterTargets returns one Target per Agent of agentType in PMM's scrape config; its hr, mr and lr jobs collapse.
func ExporterTargets(scrapeCfg, agentType string) ([]Target, error) {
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
			if sc.Labels["agent_type"] != agentType || len(sc.Targets) == 0 {
				continue
			}
			if job.BasicAuth == nil || job.BasicAuth.Password == "" || sc.Labels["service_name"] == "" || sc.Labels["agent_id"] == "" {
				return nil, fmt.Errorf("malformed %s job %s: needs a basic_auth password, service_name and agent_id", agentType, job.JobName)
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
