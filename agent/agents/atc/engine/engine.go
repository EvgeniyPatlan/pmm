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

// Package engine is the interface between Incident Capture's engine-neutral core and one database engine's adapter.
package engine

import (
	"context"

	"github.com/sirupsen/logrus"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/explain"
	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/agents/atc/scrape"
	"github.com/percona/pmm/agent/agents/supervisor"
)

// Source reads one sample per second from one database service.
type Source interface {
	Sample(ctx context.Context, now float64) (sample.Sample, bool)
	FreeConnections(ctx context.Context) int
	OwnDBSeconds() float64
	Close()
}

// Detector holds one service's engine-specific decision state; only that service's goroutine calls it.
type Detector interface {
	Values(s sample.Sample) (raw, shown []*float64)
	Decide(x []float64, shown []*float64, s sample.Sample) (bool, string)
	TypeOf(s sample.Sample, ratios []float64, disk detect.DiskWrite) scrape.Kind
	Thresholds() []float64
	Latency(s sample.Sample) (p50, p99 *float64)
	BlockedSessions(s sample.Sample) int
	DigestSeconds(s sample.Sample) map[string]float64
}

// Engine is one database engine's adapter: its signals, targets, sources, decisions, model and explanations.
type Engine interface { //nolint:interfacebloat // one adapter seam per engine; splitting it would reshape every caller
	Name() string
	Signals() []string
	Targets(scrapeConfig string) ([]scrape.Target, error)
	Credential(in supervisor.ATCInputs, agentID string) (string, bool)
	NewSource(cred string, l *logrus.Entry) (Source, error)
	NewDetector(p detect.RuleParams) Detector
	// Rules are the stand-alone rule parameters of the engine.
	Rules() detect.RuleParams
	Model() (detect.Model, error)
	Explain(kind scrape.Kind, window []sample.Sample, base explain.Baseline) explain.Explanation
	Burst(kind scrape.Kind) ([]string, int, bool)
	// Kinds are the engine's incident types in burst-priority order; the first type's first collector is the burst's required first collector.
	Kinds() []scrape.Kind
}
