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

package config

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/sirupsen/logrus"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
	"gopkg.in/yaml.v3"
)

func TestATCDefaults(t *testing.T) {
	var cfg Config
	_, err := get([]string{"--server-address=127.0.0.1"}, &cfg, logrus.WithField("test", t.Name()))
	require.NoError(t, err)
	assert.Equal(t, ATCModeOff, cfg.ATC.Mode)
	assert.Equal(t, "/usr/local/percona/pmm/data/atc", cfg.Paths.ATCDataDir)
}

func TestATCDataDirFollowsBase(t *testing.T) {
	var cfg Config
	_, err := get([]string{"--paths-base=/opt/pmm"}, &cfg, logrus.WithField("test", t.Name()))
	require.NoError(t, err)
	assert.Equal(t, "/opt/pmm/data/atc", cfg.Paths.ATCDataDir)

	var rel Config
	_, err = get([]string{"--paths-base=/opt/pmm", "--paths-atc-data-dir=x"}, &rel, logrus.WithField("test", t.Name()))
	require.NoError(t, err)
	assert.Equal(t, "/opt/pmm/x", rel.Paths.ATCDataDir)
}

func TestATCModeFromEnv(t *testing.T) {
	t.Setenv("PMM_AGENT_ATC_MODE", "rules")
	var cfg Config
	_, err := get(nil, &cfg, logrus.WithField("test", t.Name()))
	require.NoError(t, err)
	assert.Equal(t, ATCModeRules, cfg.ATC.Mode)
}

func TestATCModeValidate(t *testing.T) {
	for _, mode := range []string{ATCModeOff, ATCModeRecord, ATCModeRules, ATCModeShadow, ATCModeAssist} {
		require.NoError(t, ATC{Mode: mode}.Validate(), mode)
	}
	err := ATC{Mode: "network"}.Validate()
	require.Error(t, err)
	assert.Contains(t, err.Error(), "not available before stage 5")

	err = ATC{Mode: "bogus"}.Validate()
	require.Error(t, err)
	for _, mode := range []string{"off", "record", "rules", "shadow", "assist"} {
		assert.Contains(t, err.Error(), mode)
	}
}

func TestATCModeAssistFromEnv(t *testing.T) {
	t.Setenv("PMM_AGENT_ATC_MODE", "assist")
	var cfg Config
	_, err := get(nil, &cfg, logrus.WithField("test", t.Name()))
	require.NoError(t, err)
	assert.Equal(t, ATCModeAssist, cfg.ATC.Mode)
}

func TestATCYAMLRoundTrip(t *testing.T) {
	path := filepath.Join(t.TempDir(), "pmm-agent.yaml")
	require.NoError(t, os.WriteFile(path, []byte("atc:\n  mode: shadow\n"), 0o600))

	cfg, err := LoadFromFile(path, nil)
	require.NoError(t, err)
	assert.Equal(t, ATCModeShadow, cfg.ATC.Mode)

	out, err := yaml.Marshal(cfg)
	require.NoError(t, err)
	var back Config
	require.NoError(t, yaml.Unmarshal(out, &back))
	assert.Equal(t, ATCModeShadow, back.ATC.Mode)
}
