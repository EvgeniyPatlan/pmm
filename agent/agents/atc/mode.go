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

package atc

import (
	"fmt"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/config"
)

// effectiveMode is the capture mode a service runs under: assist needs a valid, approved model, and shadow needs a valid one.
// An unapproved model runs assist as shadow, an unusable one runs assist and shadow as rules; reason says why, or is empty.
func effectiveMode(configured string, m detect.Model, modelErr error) (string, string) {
	if configured != config.ATCModeAssist && configured != config.ATCModeShadow {
		return configured, ""
	}
	if modelErr != nil {
		return config.ATCModeRules, fmt.Sprintf("the model is unusable: %s", modelErr)
	}
	if configured == config.ATCModeAssist && !m.AssistApproved {
		return config.ATCModeShadow, fmt.Sprintf("the model %s is not approved for assist", m.Version)
	}
	return configured, ""
}

const (
	triggerRules = "rules"
	triggerModel = "model"
	triggerBoth  = "both"
)

// triggerOf names what started a capture: the rules, the model or both in the same second.
func triggerOf(byRules, byModel bool) string {
	switch {
	case byRules && byModel:
		return triggerBoth
	case byModel:
		return triggerModel
	}
	return triggerRules
}
