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
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/sample"
	"github.com/percona/pmm/agent/config"
)

// newWarmingStepper is newStepper with the production warm-up of spec 7.5.
func newWarmingStepper(t *testing.T, p pattern) *stepper {
	t.Helper()
	st := newStepper(t, config.ATCModeRules, p)
	st.m.d.warmup = defaultDeps().warmup
	return st
}

func TestWarmupIsThirtyMinutes(t *testing.T) {
	assert.Equal(t, 30*time.Minute, defaultDeps().warmup)
}

// opens runs the seconds from to to and reports whether a capture was open in any of them.
func (st *stepper) opens(t *testing.T, from, to int) bool {
	t.Helper()
	opened := false
	for sec := from; sec < to; sec++ {
		st.at(t, sec)
		opened = opened || st.s.capture != nil
	}
	return opened
}

func TestNoRulesTriggerDuringWarmup(t *testing.T) {
	st := newWarmingStepper(t, locks(1_800_000_100, 1_800_000_200))
	assert.False(t, st.opens(t, 0, 400), "a lock pile-up in the first 30 minutes opens nothing")
	assert.False(t, st.bursting())
}

func TestHardLimitTriggersDuringWarmup(t *testing.T) {
	st := newWarmingStepper(t, func(t float64) sample.Sample {
		s := calm(t)
		if t >= 1_800_000_100 {
			my(&s).Status["Threads_connected"] = 130
		}
		return s
	})
	st.run(t, 0, 102)
	require.NotNil(t, st.s.capture)
	assert.Equal(t, "hard limit: connections", st.s.capture.Reason)
}

func TestRulesTriggerAfterWarmup(t *testing.T) {
	st := newWarmingStepper(t, locks(1_800_001_900, 1e12))
	require.False(t, st.opens(t, 0, 1900))
	assert.True(t, st.opens(t, 1900, 1915), "the same pile-up after 30 minutes opens a capture")
	assert.Equal(t, "rules", st.s.capture.Reason)
}

func TestWarmupCountsFromTheServicesFirstSample(t *testing.T) {
	early, late := locks(1_800_002_000, 1_800_002_100), locks(1_800_002_850, 1e12)
	st := newWarmingStepper(t, func(t float64) sample.Sample {
		if t < 1_800_002_500 {
			return early(t)
		}
		return late(t)
	})
	st.src.missing.Store(true)
	st.run(t, 0, 1000)
	st.src.missing.Store(false)
	assert.False(t, st.opens(t, 1000, 2850), "a pile-up 1000 s after the first sample is still in warm-up")
	assert.True(t, st.opens(t, 2850, 2865), "30 minutes after the first sample")
}
