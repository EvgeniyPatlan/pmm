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
	"fmt"
	"strconv"

	"gopkg.in/yaml.v3"
)

// RelabelConfig is the burst vmagent's remote-write relabelling: burst series and its own up/scrape_* get atc_ prefixes.
const RelabelConfig = `- source_labels: [job, __name__]
  regex: 'atc_burst;(.+)'
  target_label: __name__
  replacement: 'atc_burst_$1'
- source_labels: [job, __name__]
  regex: 'atc_agent;(up|scrape_.+)'
  target_label: __name__
  replacement: 'atc_agent_$1'
`

// Job is the one burst running on this host: the engine's collectors and interval for the incident type, and
// Allowed, the engine's burst collectors of all types with the one every burst starts with first.
type Job struct {
	Target     Target
	Kind       Kind
	Collectors []string
	IntervalS  int
	Allowed    []string
}

// SelfJob is incident capture's own loopback metrics endpoint.
type SelfJob struct {
	Address string
}

type params struct {
	Collect []string `yaml:"collect[],omitempty"`
}

type tlsConfig struct {
	InsecureSkipVerify bool `yaml:"insecure_skip_verify"`
}

type outJob struct {
	JobName         string         `yaml:"job_name"`
	HonorLabels     bool           `yaml:"honor_labels,omitempty"`
	HonorTimestamps bool           `yaml:"honor_timestamps"`
	NoStaleMarkers  bool           `yaml:"no_stale_markers,omitempty"`
	Params          *params        `yaml:"params,omitempty"`
	ScrapeInterval  string         `yaml:"scrape_interval"`
	ScrapeTimeout   string         `yaml:"scrape_timeout"`
	MetricsPath     string         `yaml:"metrics_path"`
	Scheme          string         `yaml:"scheme"`
	StaticConfigs   []staticConfig `yaml:"static_configs"`
	BasicAuth       *basicAuth     `yaml:"basic_auth,omitempty"`
	TLSConfig       *tlsConfig     `yaml:"tls_config,omitempty"`
	FollowRedirects bool           `yaml:"follow_redirects"`
}

// RenderConfig renders the burst vmagent's scrape config: the self job always, and the burst job when one runs.
// Only one burst runs per host (spec 7.7), so the burst job is always named atc_burst.
func RenderConfig(burst *Job, self SelfJob) (string, error) {
	jobs := []outJob{{
		JobName:         "atc_agent",
		HonorLabels:     true,
		HonorTimestamps: false,
		ScrapeInterval:  "5s",
		ScrapeTimeout:   "4s",
		MetricsPath:     "/metrics",
		Scheme:          "http",
		StaticConfigs:   []staticConfig{{Targets: []string{self.Address}}},
	}}
	if burst != nil {
		collectors, interval := burst.Collectors, burst.IntervalS
		err := check(collectors, interval, burst.Allowed)
		if err != nil {
			return "", fmt.Errorf("burst for incident type %s: %w", burst.Kind, err)
		}
		t := burst.Target
		j := outJob{
			JobName:        "atc_burst",
			NoStaleMarkers: true,
			Params:         &params{Collect: collectors},
			ScrapeInterval: strconv.Itoa(interval) + "s",
			ScrapeTimeout:  strconv.Itoa(interval-1) + "s",
			MetricsPath:    t.MetricsPath,
			Scheme:         t.Scheme,
			StaticConfigs:  []staticConfig{{Targets: []string{t.Address}, Labels: t.Labels}},
			BasicAuth:      &basicAuth{Username: t.Username, Password: t.Password},
		}
		if t.Scheme == "https" {
			j.TLSConfig = &tlsConfig{InsecureSkipVerify: true}
		}
		jobs = append(jobs, j)
	}
	out, err := yaml.Marshal(struct {
		Global        map[string]any `yaml:"global"`
		ScrapeConfigs []outJob       `yaml:"scrape_configs"`
	}{Global: map[string]any{}, ScrapeConfigs: jobs})
	if err != nil {
		return "", fmt.Errorf("cannot render the burst config: %w", err)
	}
	return string(out), nil
}
