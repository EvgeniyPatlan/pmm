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

package detect_test

import (
	"encoding/json"
	"os"
	"strings"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/detect"
	"github.com/percona/pmm/agent/agents/atc/engine/mysql"
)

const mysqlModelFile = "../engine/mysql/testdata/classifier_mysql_round3.json"

var round3Weights = []float64{
	1.0756759298641003, 0.1315233777166755, 0.8470395500392598, 0.13497513868242278, 0.19354578739863573,
	0.002661572636303576, 0.016033704054323923, -0.05990742236923339, 0.0955462815272578, 0.0,
	0.32074173913198867, 0.13873182049008984, 0.49571000465871673, 0.0, 0.0,
}

func readModelFile(t *testing.T) map[string]any {
	t.Helper()
	data, err := os.ReadFile(mysqlModelFile)
	require.NoError(t, err)
	var doc map[string]any
	require.NoError(t, json.Unmarshal(data, &doc))
	return doc
}

func TestLoadModelRound3(t *testing.T) {
	data, err := os.ReadFile(mysqlModelFile)
	require.NoError(t, err)
	signals := mysql.New().Signals()

	m, err := detect.LoadModel(data, "mysql", signals)
	require.NoError(t, err)
	assert.Equal(t, "mysql", m.Engine)
	assert.Equal(t, "round3-cba454d", m.Version)
	assert.Equal(t, "cba454d", m.LabCommit)
	assert.Equal(t, signals, m.Signals)
	assert.InDelta(t, 0.635, m.Classifier.Cut, 0)
	assert.Equal(t, detect.AssistSettings{Cut: 0.7, Scale: 1.5, Hold: 3}, m.Assist)
	assert.False(t, m.AssistApproved)
	require.Len(t, m.Classifier.W, len(round3Weights))
	for i, w := range round3Weights {
		assert.InDelta(t, w, m.Classifier.W[i], 0, "weight %d", i)
	}
	assert.InDelta(t, -0.9048749375285834, m.Classifier.B, 0)
}

func TestLoadModelRefuses(t *testing.T) {
	signals := mysql.New().Signals()
	cases := []struct {
		name   string
		engine string
		edit   func(doc map[string]any)
		raw    string
		want   string
	}{
		{name: "engine", engine: "postgresql", edit: func(map[string]any) {}, want: "engine"},
		{name: "signal order", engine: "mysql", edit: func(d map[string]any) {
			s := d["signals"].([]any)
			s[0], s[1] = s[1], s[0]
		}, want: "signals"},
		{name: "weights", engine: "mysql", edit: func(d map[string]any) {
			w := d["w"].([]any)
			d["w"] = w[:len(w)-1]
		}, want: "weights"},
		{name: "shadow cut", engine: "mysql", edit: func(d map[string]any) {
			d["shadow"] = map[string]any{"cut": 0.0}
		}, want: "shadow.cut"},
		{name: "assist cut", engine: "mysql", edit: func(d map[string]any) {
			d["assist"].(map[string]any)["cut"] = 1.0
		}, want: "assist.cut"},
		{name: "assist scale", engine: "mysql", edit: func(d map[string]any) {
			d["assist"].(map[string]any)["scale"] = 0.0
		}, want: "assist.scale"},
		{name: "assist hold", engine: "mysql", edit: func(d map[string]any) {
			d["assist"].(map[string]any)["hold"] = 0
		}, want: "assist.hold"},
		{name: "bad json", engine: "mysql", raw: "not json", want: "model"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			data := []byte(tc.raw)
			if tc.raw == "" {
				doc := readModelFile(t)
				tc.edit(doc)
				var err error
				data, err = json.Marshal(doc)
				require.NoError(t, err)
			}
			_, err := detect.LoadModel(data, tc.engine, signals)
			require.Error(t, err)
			assert.True(t, strings.Contains(err.Error(), tc.want), err.Error())
		})
	}
}
