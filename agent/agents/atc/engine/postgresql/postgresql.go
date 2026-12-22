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

// Package postgresql is Incident Capture's PostgreSQL engine adapter: its signals, targets, sampler, rules, incident
// types and explanations.
package postgresql

import (
	_ "embed"
	"slices"
	"time"

	"github.com/sirupsen/logrus"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine"
	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/dsn"
	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/sampler"
	"github.com/percona/pmm/agent/agents/atc/explain"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
	"github.com/percona/pmm/agent/agents/supervisor"
)

const (
	name     = "postgresql"
	procRoot = "/proc"
)

//go:embed classifier_postgresql_pg1.json
var modelPG1 []byte

type adapter struct{}

// New returns the PostgreSQL engine.
func New() engine.Engine { //nolint:ireturn // the engine registry holds Engine values
	return adapter{}
}

func (adapter) Name() string {
	return name
}

func (adapter) Signals() []string {
	return slices.Clone(signals)
}

func (adapter) Targets(scrapeConfig string) ([]scrape.Target, error) {
	return targets(scrapeConfig)
}

func (adapter) Credential(in supervisor.ATCInputs, agentID string) (string, bool) {
	d, ok := in.PostgresDSN[agentID]
	return d, ok
}

func (adapter) NewSource(cred string, l *logrus.Entry) (engine.Source, error) { //nolint:ireturn // Source is the engine seam
	c, err := dsn.Parse(cred)
	if err != nil {
		return nil, err
	}
	return sampler.New(sampler.PostgresDialer(c), unixNow, procRoot, l), nil
}

func (adapter) NewDetector(p detect.RuleParams) engine.Detector { //nolint:ireturn // Detector is the engine seam
	return &detector{p: p, rules: newRules(p)}
}

func (adapter) Rules() detect.RuleParams {
	return defaultRules
}

func (adapter) Model() (detect.Model, error) {
	return detect.LoadModel(modelPG1, name, signals)
}

func (adapter) Explain(kind scrape.Kind, window []sample.Sample, base explain.Baseline) explain.Explanation {
	return Explain(kind, window, base)
}

func (adapter) Burst(kind scrape.Kind) ([]string, int, bool) {
	c, ok := collectors[kind]
	if !ok {
		return nil, 0, false
	}
	return slices.Clone(c), intervalS[kind], true
}

func (adapter) Kinds() []scrape.Kind {
	return slices.Clone(kinds)
}

func unixNow() float64 {
	return float64(time.Now().UnixNano()) / nanosPerSecond
}

// detector is the PostgreSQL decision state of one service.
type detector struct {
	p     detect.RuleParams
	carry carry
	rules *rules
}

func (d *detector) Values(s sample.Sample) ([]*float64, []*float64) {
	return values(s), d.carry.values(s)
}

func (d *detector) Decide(x []float64, shown []*float64, s sample.Sample) (bool, string) {
	return d.rules.decide(x, shown, s)
}

func (d *detector) TypeOf(s sample.Sample, ratios []float64, disk detect.DiskWrite) scrape.Kind {
	return typeOf(s, ratios, disk)
}

func (d *detector) Thresholds() []float64 {
	return detect.Thresholds(ruleSigns, d.p, len(signals))
}

// Latency is always unknown: PostgreSQL reports a statement mean time, which is neither p50 nor p99.
func (d *detector) Latency(sample.Sample) (*float64, *float64) {
	return nil, nil
}

func (d *detector) BlockedSessions(s sample.Sample) int {
	a := readings(s).Activity
	if a == nil {
		return 0
	}
	return a.LockWaiters
}

func (d *detector) DigestSeconds(s sample.Sample) map[string]float64 {
	out := make(map[string]float64)
	for _, x := range readings(s).Statements {
		if x.SecondsDelta != nil {
			out[x.QueryID] += *x.SecondsDelta
		}
	}
	return out
}

// nanosPerSecond is the nanoseconds in a second.
const nanosPerSecond = 1e9
