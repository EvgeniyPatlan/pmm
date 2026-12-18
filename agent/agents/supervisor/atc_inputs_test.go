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

package supervisor

import (
	"context"
	"regexp"
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/config"
	agentv1 "github.com/percona/pmm/api/agent/v1"
	inventoryv1 "github.com/percona/pmm/api/inventory/v1"
)

var defaultVMEnv = []string{
	"VMAGENT_loggerLevel=INFO",
	"VMAGENT_promscrape_maxScrapeSize=64MiB",
	"VMAGENT_remoteWrite_basicAuth_password={{.server_password}}",
	"VMAGENT_remoteWrite_basicAuth_username={{.server_username}}",
	"VMAGENT_remoteWrite_maxDiskUsagePerURL=1GiB",
	"VMAGENT_remoteWrite_tlsInsecureSkipVerify={{.server_insecure}}",
	"VMAGENT_remoteWrite_url={{.server_url}}/victoriametrics/api/v1/write",
}

type fixedVersion struct{}

func (fixedVersion) BinaryVersion(string, int, *regexp.Regexp, ...string) (string, error) {
	return "0.0.0", nil
}

func atcSupervisor(t *testing.T) *Supervisor {
	t.Helper()
	ctx, cancel := context.WithCancel(t.Context())
	t.Cleanup(cancel)
	cfg := config.NewStorage(&config.Config{
		Paths:         config.Paths{TempDir: t.TempDir(), VMAgent: "sleep", MySQLdExporter: "sleep", PostgresExporter: "sleep"},
		Ports:         config.Ports{Min: 65300, Max: 65399},
		Server:        config.Server{Address: "localhost:8443", Username: "admin", Password: "secret"},
		LogLinesCount: 1,
	})
	s := NewSupervisor(ctx, fixedVersion{}, cfg)
	go s.Run(ctx)
	return s
}

func atcState(scrape string, env []string) *agentv1.SetStateRequest {
	return &agentv1.SetStateRequest{
		AgentProcesses: map[string]*agentv1.SetStateRequest_AgentProcess{
			"vm1": {
				Type:      inventoryv1.AgentType_AGENT_TYPE_VM_AGENT,
				Args:      []string{"30"},
				Env:       env,
				TextFiles: map[string]string{"vmagentscrapecfg": scrape},
			},
			"my1": {
				Type:      inventoryv1.AgentType_AGENT_TYPE_MYSQLD_EXPORTER,
				Args:      []string{"30"},
				TextFiles: map[string]string{"myCnf": "[client]\nhost=127.0.0.1\n"},
			},
		},
	}
}

func receive(t *testing.T, ch <-chan ATCInputs) (ATCInputs, bool) {
	t.Helper()
	select {
	case in := <-ch:
		return in, true
	case <-time.After(300 * time.Millisecond):
		return ATCInputs{}, false
	}
}

func TestATCInputsPublishedOnChange(t *testing.T) {
	s := atcSupervisor(t)
	ch := s.ATCInputs()

	s.SetState(t.Context(), atcState("scrape-1", defaultVMEnv))
	in, ok := receive(t, ch)
	require.True(t, ok)
	assert.Equal(t, "scrape-1", in.ScrapeConfig)
	assert.Equal(t, "[client]\nhost=127.0.0.1\n", in.MyCnf["my1"])
	assert.True(t, in.Standalone)
	assert.Empty(t, in.ExtraVMEnv)

	s.SetState(t.Context(), atcState("scrape-1", defaultVMEnv))
	_, ok = receive(t, ch)
	assert.False(t, ok, "an unchanged state publishes nothing")

	s.SetState(t.Context(), atcState("scrape-2", defaultVMEnv))
	in, ok = receive(t, ch)
	require.True(t, ok)
	assert.Equal(t, "scrape-2", in.ScrapeConfig)
}

func TestATCInputsLatestWins(t *testing.T) {
	s := atcSupervisor(t)
	ch := s.ATCInputs()
	for _, c := range []string{"a", "b", "c"} {
		s.SetState(t.Context(), atcState(c, defaultVMEnv))
	}
	in, ok := receive(t, ch)
	require.True(t, ok)
	assert.Equal(t, "c", in.ScrapeConfig)
	_, ok = receive(t, ch)
	assert.False(t, ok)
}

func TestATCInputsExtraEnv(t *testing.T) {
	s := atcSupervisor(t)
	ch := s.ATCInputs()
	s.SetState(t.Context(), atcState("x", append(append([]string{}, defaultVMEnv...), "VMAGENT_foo=1")))
	in, ok := receive(t, ch)
	require.True(t, ok)
	assert.Equal(t, []string{"VMAGENT_foo"}, in.ExtraVMEnv)
	assert.False(t, in.Standalone)
}

func TestATCInputsInjectedURLIsNotStandalone(t *testing.T) {
	s := atcSupervisor(t)
	ch := s.ATCInputs()
	env := []string{"VMAGENT_remoteWrite_url=https://vm.example:8428/api/v1/write"}
	s.SetState(t.Context(), atcState("x", env))
	in, ok := receive(t, ch)
	require.True(t, ok)
	assert.False(t, in.Standalone)
	for _, v := range in.ExtraVMEnv {
		assert.NotContains(t, v, "=")
	}
}

func TestATCInputsNoVMAgent(t *testing.T) {
	s := atcSupervisor(t)
	ch := s.ATCInputs()
	s.SetState(t.Context(), atcState("x", defaultVMEnv))
	_, ok := receive(t, ch)
	require.True(t, ok)

	s.SetState(t.Context(), &agentv1.SetStateRequest{})
	in, ok := receive(t, ch)
	require.True(t, ok)
	assert.Empty(t, in.ScrapeConfig)
	assert.Empty(t, in.MyCnf)
}

func TestReservePortUsesRegistry(t *testing.T) {
	s := atcSupervisor(t)
	port, err := s.ReservePort()
	require.NoError(t, err)
	assert.Equal(t, uint16(65300), port)

	s.SetState(t.Context(), &agentv1.SetStateRequest{
		AgentProcesses: map[string]*agentv1.SetStateRequest_AgentProcess{
			"sleep1": {Type: typeTestSleep, Args: []string{"30"}},
		},
	})
	list := s.AgentsList()
	require.Len(t, list, 1)
	assert.NotEqual(t, port, uint16(list[0].ListenPort))

	require.NoError(t, s.ReleasePort(port))
	require.Error(t, s.ReleasePort(port))
}

const testPostgresDSN = "postgres://pmm:x@127.0.0.1:5432/postgres?sslmode=disable"

func postgresState(env []string) *agentv1.SetStateRequest {
	st := atcState("scrape-1", defaultVMEnv)
	st.AgentProcesses["pg1"] = &agentv1.SetStateRequest_AgentProcess{
		Type: inventoryv1.AgentType_AGENT_TYPE_POSTGRES_EXPORTER,
		Args: []string{"30"},
		Env:  env,
	}
	return st
}

func TestPublishATCInputsPostgresDSN(t *testing.T) {
	s := atcSupervisor(t)
	ch := s.ATCInputs()

	s.SetState(t.Context(), postgresState([]string{"FOO=1", "DATA_SOURCE_NAME=" + testPostgresDSN}))
	in, ok := receive(t, ch)
	require.True(t, ok)
	assert.Equal(t, testPostgresDSN, in.PostgresDSN["pg1"])

	s.SetState(t.Context(), postgresState([]string{"FOO=1", "DATA_SOURCE_NAME=" + testPostgresDSN}))
	_, ok = receive(t, ch)
	assert.False(t, ok, "an unchanged state publishes nothing")

	s.SetState(t.Context(), postgresState([]string{"FOO=1", "DATA_SOURCE_NAME=" + testPostgresDSN + "&x=1"}))
	in, ok = receive(t, ch)
	require.True(t, ok, "a changed DSN publishes again")
	assert.Equal(t, testPostgresDSN+"&x=1", in.PostgresDSN["pg1"])
}

func TestPublishATCInputsPostgresWithoutDSN(t *testing.T) {
	s := atcSupervisor(t)
	ch := s.ATCInputs()

	s.SetState(t.Context(), postgresState([]string{"FOO=1"}))
	in, ok := receive(t, ch)
	require.True(t, ok)
	assert.NotContains(t, in.PostgresDSN, "pg1")
}
