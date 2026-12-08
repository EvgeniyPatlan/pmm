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
//
// Parts of this package are ports of obs-agent (MIT License, Copyright (c) 2026 Evgeniy Patlan)
// and of the pmm-capture-lab spike; their notice is kept in NOTICE-atc.md.

// Package atc captures incident detail for local MySQL services. It is off by default.
//
// When enabled (pmm-agent.yaml `atc.mode`), it samples each eligible MySQL service every second over
// one connection, keeps a short in-memory record, fires lab-tuned rules, and runs short fast bursts of
// already-enabled exporter collectors through a second vmagent, inside fixed guards. Each capture is
// explained with a fixed template and exported as atc_* metrics. Design:
// docs/superpowers/specs/2026-11-30-pmm-incident-capture-design.md in the pmm-integration workspace.
package atc
