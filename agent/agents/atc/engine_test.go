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
	"strings"
	"testing"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/engine"
	"github.com/percona/pmm/agent/agents/atc/scrape"
	"github.com/percona/pmm/agent/config"
)

// noBurstEngine is an engine with no burst collectors for any incident type.
type noBurstEngine struct {
	engine.Engine
}

func (noBurstEngine) Burst(scrape.Kind) ([]string, int, bool) {
	return nil, 0, false
}

func TestEngineLabelOnEverySeries(t *testing.T) {
	h := newHarness(t, config.ATCModeShadow)
	h.pattern = locks(1_800_000_020, 1e12)
	h.run()
	h.send(h.inputs("db1"))
	eventually(t, "an incident for db1", func() bool {
		m := h.mgr.Load()
		return m != nil && len(gathered(t, m.metrics, "atc_incident_info")) == 1
	})
	reg := prometheus.NewPedanticRegistry()
	require.NoError(t, reg.Register(h.mgr.Load().metrics))
	mfs, err := reg.Gather()
	require.NoError(t, err)
	require.NotEmpty(t, mfs)
	for _, mf := range mfs {
		require.True(t, strings.HasPrefix(mf.GetName(), "atc_"), mf.GetName())
		for _, m := range mf.GetMetric() {
			assert.Equal(t, "mysql", label(m, "engine"), mf.GetName())
		}
	}
}

func TestBurstSkippedWithoutCollectors(t *testing.T) {
	st := newStepper(t, config.ATCModeRules, locks(1_800_000_100, 1e12))
	targets, err := st.h.d.engines[0].Targets("db1")
	require.NoError(t, err)
	st.s, err = st.m.newService(targets[0], noBurstEngine{st.h.d.engines[0]}, st.src)
	require.NoError(t, err)
	applied := st.h.vm.applied()
	sec := 0
	for ; st.s.capture == nil && sec < 115; sec++ {
		st.at(t, sec)
	}
	require.NotNil(t, st.s.capture, "a capture opens for the lock pile-up")
	for range 30 {
		st.at(t, sec)
		sec++
	}
	assert.Equal(t, applied, st.h.vm.applied(), "no burst config is applied")
	assert.False(t, st.s.burstOn)
	assert.NotNil(t, st.s.capture, "the capture stays open")
	want := "Burst for capture " + st.s.capture.ID + " skipped: engine mysql has no collectors for locks."
	assert.Equal(t, 1, st.h.logged(want))
}
