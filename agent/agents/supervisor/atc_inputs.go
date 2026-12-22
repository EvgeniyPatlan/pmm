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

package supervisor

import (
	"maps"
	"slices"
	"strings"

	inventoryv1 "github.com/percona/pmm/api/inventory/v1"
)

// standaloneRemoteWriteURL is the remote-write URL template pmm-managed gives vmagent on a standalone server.
const standaloneRemoteWriteURL = "VMAGENT_remoteWrite_url={{.server_url}}/victoriametrics/api/v1/write"

// templateVMEnv lists the VMAGENT_* variables pmm-managed sets itself; anything else was injected.
var templateVMEnv = []string{
	"VMAGENT_loggerLevel",
	"VMAGENT_promscrape_maxScrapeSize",
	"VMAGENT_remoteWrite_basicAuth_password",
	"VMAGENT_remoteWrite_basicAuth_username",
	"VMAGENT_remoteWrite_maxDiskUsagePerURL",
	"VMAGENT_remoteWrite_tlsInsecureSkipVerify",
	"VMAGENT_remoteWrite_url",
}

// ATCInputs is what incident capture needs from the state pmm-managed sent.
type ATCInputs struct {
	// ScrapeConfig is the vmagent scrape config text, empty when no vmagent runs.
	ScrapeConfig string
	// Standalone is true when vmagent writes to the standalone server default with no injected VMAGENT_* variables.
	Standalone bool
	// ExtraVMEnv names the VMAGENT_* variables beyond the server template defaults; values never leave the supervisor.
	ExtraVMEnv []string
	// MyCnf maps each mysqld_exporter Agent ID to its myCnf text file.
	MyCnf map[string]string
	// PostgresDSN maps each postgres_exporter Agent ID to its DATA_SOURCE_NAME value.
	PostgresDSN map[string]string
}

func (a ATCInputs) equal(b ATCInputs) bool {
	return a.ScrapeConfig == b.ScrapeConfig && a.Standalone == b.Standalone &&
		slices.Equal(a.ExtraVMEnv, b.ExtraVMEnv) && maps.Equal(a.MyCnf, b.MyCnf) &&
		maps.Equal(a.PostgresDSN, b.PostgresDSN)
}

// ATCInputs returns a channel that carries the latest inputs whenever they change.
func (s *Supervisor) ATCInputs() <-chan ATCInputs {
	return s.atcInputs
}

// ReservePort reserves a listen port from the Agents' range for incident capture.
func (s *Supervisor) ReservePort() (uint16, error) {
	return s.portsRegistry.Reserve()
}

// ReleasePort gives back a port reserved with ReservePort.
func (s *Supervisor) ReleasePort(port uint16) error {
	return s.portsRegistry.Release(port)
}

// publishATCInputs sends the inputs from the requested state when they changed; it must be called with s.rw held.
func (s *Supervisor) publishATCInputs() {
	in := ATCInputs{MyCnf: make(map[string]string), PostgresDSN: make(map[string]string)}
	vmagents := 0
	for id, info := range s.agentProcesses {
		st := info.requestedState
		switch st.GetType() {
		case inventoryv1.AgentType_AGENT_TYPE_VM_AGENT:
			vmagents++
			in.ScrapeConfig = st.GetTextFiles()["vmagentscrapecfg"]
			in.Standalone = slices.Contains(st.GetEnv(), standaloneRemoteWriteURL)
			in.ExtraVMEnv = extraVMEnv(st.GetEnv())
		case inventoryv1.AgentType_AGENT_TYPE_MYSQLD_EXPORTER:
			cnf, ok := st.GetTextFiles()["myCnf"]
			if ok {
				in.MyCnf[id] = cnf
			}
		case inventoryv1.AgentType_AGENT_TYPE_POSTGRES_EXPORTER:
			dsn, ok := postgresDSN(st.GetEnv())
			if ok {
				in.PostgresDSN[id] = dsn
			}
		}
	}
	if vmagents != 1 {
		in.ScrapeConfig, in.Standalone, in.ExtraVMEnv = "", false, nil
	}
	in.Standalone = in.Standalone && len(in.ExtraVMEnv) == 0

	if s.atcLast != nil && s.atcLast.equal(in) {
		return
	}
	s.atcLast = &in
	select {
	case <-s.atcInputs:
	default:
	}
	s.atcInputs <- in
}

func extraVMEnv(env []string) []string {
	var extra []string
	for _, e := range env {
		name, _, _ := strings.Cut(e, "=")
		if strings.HasPrefix(name, "VMAGENT_") && !slices.Contains(templateVMEnv, name) {
			extra = append(extra, name)
		}
	}
	slices.Sort(extra)
	return extra
}

func postgresDSN(env []string) (string, bool) {
	for _, e := range env {
		dsn, ok := strings.CutPrefix(e, "DATA_SOURCE_NAME=")
		if ok {
			return dsn, true
		}
	}
	return "", false
}
