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
