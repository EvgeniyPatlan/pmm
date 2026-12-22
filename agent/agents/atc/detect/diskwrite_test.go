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
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/sample"
)

func TestDiskWriteRatio(t *testing.T) {
	assert.InDelta(t, 10, DiskWrite{Ms: new(5.0), NormalMs: new(0.5)}.Ratio(), 1e-12)
	assert.InDelta(t, 25, DiskWrite{Ms: new(2.5), NormalMs: new(0.0)}.Ratio(), 1e-12, "the normal is floored at 0.1 ms")
	assert.InDelta(t, 1, DiskWrite{Ms: new(5.0)}.Ratio(), 0)
	assert.InDelta(t, 1, DiskWrite{NormalMs: new(0.5)}.Ratio(), 0)
}

func TestDiskWritesNormalAndFreshness(t *testing.T) {
	host := func(t float64, ms *float64) sample.Sample {
		return sample.Sample{Time: t, Host: &sample.Host{DiskWriteLatencyMs: ms}}
	}
	d := NewDiskWrites()
	got := d.Observe(sample.Sample{Time: 0})
	assert.Nil(t, got.Ms)
	assert.Nil(t, got.NormalMs)

	var at float64
	for ; at < 600; at += 5 {
		d.Observe(host(at, new(0.5)))
		d.Observe(sample.Sample{Time: at + 1})
	}
	got = d.Observe(host(at, new(5.0)))
	require.NotNil(t, got.Ms)
	assert.InDelta(t, 5, *got.Ms, 1e-12)
	assert.InDelta(t, 0.5, *got.NormalMs, 1e-12)
	assert.True(t, got.Slow())

	got = d.Observe(sample.Sample{Time: at + 4})
	require.NotNil(t, got.Ms, "a reading stays current between host reads")
	assert.InDelta(t, 5, *got.Ms, 1e-12)
	assert.Nil(t, d.Observe(sample.Sample{Time: at + 11}).Ms, "a reading older than 10 s is stale")

	assert.Nil(t, d.Observe(host(at+15, nil)).Ms, "no writes completed: no reading")

	for k := 1.0; k <= 120; k += 5 {
		d.Observe(host(at+15+k, new(5.0)))
	}
	got = d.Observe(sample.Sample{Time: at + 140})
	assert.InDelta(t, 0.5, *got.NormalMs, 1e-12, "two slow minutes leave the 10-minute median alone")
	for k := 0.0; k < 600; k += 5 {
		d.Observe(host(at+140+k, new(5.0)))
	}
	got = d.Observe(sample.Sample{Time: at + 741})
	assert.InDelta(t, 5, *got.NormalMs, 1e-12, "ten slow minutes become the normal")
}
