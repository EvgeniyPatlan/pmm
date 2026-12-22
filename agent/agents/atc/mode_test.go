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

package atc

import (
	"errors"
	"testing"

	"github.com/stretchr/testify/assert"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/config"
)

func TestEffectiveMode(t *testing.T) {
	approved := detect.Model{Version: "v1", AssistApproved: true}
	unapproved := detect.Model{Version: "v1"}
	broken := errors.New("weights do not match")

	for name, c := range map[string]struct {
		configured string
		model      detect.Model
		err        error
		mode       string
		reason     string
	}{
		"assist approved":    {config.ATCModeAssist, approved, nil, config.ATCModeAssist, ""},
		"assist unapproved":  {config.ATCModeAssist, unapproved, nil, config.ATCModeShadow, "not approved"},
		"assist model error": {config.ATCModeAssist, approved, broken, config.ATCModeRules, "weights do not match"},
		"shadow model error": {config.ATCModeShadow, approved, broken, config.ATCModeRules, "weights do not match"},
		"shadow approved":    {config.ATCModeShadow, approved, nil, config.ATCModeShadow, ""},
		"shadow unapproved":  {config.ATCModeShadow, unapproved, nil, config.ATCModeShadow, ""},
		"rules approved":     {config.ATCModeRules, approved, nil, config.ATCModeRules, ""},
		"rules model error":  {config.ATCModeRules, approved, broken, config.ATCModeRules, ""},
		"off model error":    {config.ATCModeOff, approved, broken, config.ATCModeOff, ""},
		"record model error": {config.ATCModeRecord, approved, broken, config.ATCModeRecord, ""},
		"record unapproved":  {config.ATCModeRecord, unapproved, nil, config.ATCModeRecord, ""},
		"empty stays empty":  {"", approved, broken, "", ""},
	} {
		t.Run(name, func(t *testing.T) {
			mode, reason := effectiveMode(c.configured, c.model, c.err)
			assert.Equal(t, c.mode, mode)
			if c.reason == "" {
				assert.Empty(t, reason)
				return
			}
			assert.Contains(t, reason, c.reason)
		})
	}
}
