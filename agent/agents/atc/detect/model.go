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

package detect

import (
	"encoding/json"
	"errors"
	"fmt"
	"slices"
)

// AssistSettings are the rules-plus-classifier settings of a model.
type AssistSettings struct {
	Cut   float64 `json:"cut"`
	Scale float64 `json:"scale"`
	Hold  int     `json:"hold"`
}

// Model is one engine's self-describing classifier file.
type Model struct {
	Engine, Version, LabCommit, Source string
	Signals                            []string
	// Classifier holds the weights, the bias and the shadow cut.
	Classifier     Classifier
	Assist         AssistSettings
	AssistApproved bool
}

type modelFile struct {
	Engine    string    `json:"engine"`
	Version   string    `json:"version"`
	LabCommit string    `json:"lab_commit"`
	Source    string    `json:"source"`
	Signals   []string  `json:"signals"`
	W         []float64 `json:"w"`
	B         float64   `json:"b"`
	Shadow    struct {
		Cut float64 `json:"cut"`
	} `json:"shadow"`
	Assist         AssistSettings `json:"assist"`
	AssistApproved bool           `json:"assist_approved"`
}

// LoadModel parses and validates a model file for the named engine and its signals.
func LoadModel(data []byte, engine string, signals []string) (Model, error) {
	var f modelFile
	err := json.Unmarshal(data, &f)
	if err != nil {
		return Model{}, fmt.Errorf("model file: %w", err)
	}
	switch {
	case f.Engine != engine:
		return Model{}, fmt.Errorf("model engine is '%s', want '%s'", f.Engine, engine)
	case f.Version == "":
		return Model{}, errors.New("model version is empty")
	case !slices.Equal(f.Signals, signals):
		return Model{}, fmt.Errorf("model signals %v differ from the engine's %v", f.Signals, signals)
	case len(f.W) != len(signals)+extraColumns:
		return Model{}, fmt.Errorf("model has %d weights, want %d for %d signals", len(f.W), len(signals)+extraColumns, len(signals))
	case f.Shadow.Cut <= 0 || f.Shadow.Cut >= 1:
		return Model{}, fmt.Errorf("model shadow.cut %v is not in (0, 1)", f.Shadow.Cut)
	case f.Assist.Cut <= 0 || f.Assist.Cut >= 1:
		return Model{}, fmt.Errorf("model assist.cut %v is not in (0, 1)", f.Assist.Cut)
	case f.Assist.Scale <= 0:
		return Model{}, fmt.Errorf("model assist.scale %v is not positive", f.Assist.Scale)
	case f.Assist.Hold < 1:
		return Model{}, fmt.Errorf("model assist.hold %d is below 1", f.Assist.Hold)
	}
	return Model{
		Engine: f.Engine, Version: f.Version, LabCommit: f.LabCommit, Source: f.Source,
		Signals:        slices.Clone(f.Signals),
		Classifier:     Classifier{W: f.W, B: f.B, Cut: f.Shadow.Cut, Source: f.Source},
		Assist:         f.Assist,
		AssistApproved: f.AssistApproved,
	}, nil
}
