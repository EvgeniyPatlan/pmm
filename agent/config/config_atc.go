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

package config

import (
	"fmt"
	"slices"
	"strings"
)

// Incident capture modes.
const (
	ATCModeOff    = "off"
	ATCModeRecord = "record"
	ATCModeRules  = "rules"
	ATCModeShadow = "shadow"
	ATCModeAssist = "assist"
)

var atcModes = []string{ATCModeOff, ATCModeRecord, ATCModeRules, ATCModeShadow, ATCModeAssist}

// ATC configures incident capture; it is off by default.
type ATC struct {
	Mode string `yaml:"mode"`
}

// Validate reports whether the mode is one this build supports.
func (a ATC) Validate() error {
	if a.Mode == "network" {
		return fmt.Errorf("incident capture mode 'network' is not available before stage 5; use one of %s", strings.Join(atcModes, ", "))
	}
	if !slices.Contains(atcModes, a.Mode) {
		return fmt.Errorf("unknown incident capture mode '%s'; use one of %s", a.Mode, strings.Join(atcModes, ", "))
	}
	return nil
}
