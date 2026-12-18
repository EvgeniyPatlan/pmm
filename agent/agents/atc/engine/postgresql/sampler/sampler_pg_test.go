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

package sampler

import (
	"os"
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/dsn"
)

func realDialer(t *testing.T) Dialer {
	t.Helper()
	if testing.Short() {
		t.Skip("real PostgreSQL test skipped in short mode")
	}
	raw := os.Getenv("ATC_TEST_PG_DSN")
	if raw == "" {
		t.Skip("ATC_TEST_PG_DSN is not set")
	}
	c, err := dsn.Parse(raw)
	require.NoError(t, err)
	return PostgresDialer(c)
}

func TestRealServerSample(t *testing.T) {
	dial := realDialer(t)
	start := time.Now()
	clock := func() float64 { return time.Since(start).Seconds() }
	s := New(dial, clock, "/proc")
	t.Cleanup(s.Close)

	var got []view
	for i := range 3 {
		for clock() < float64(i) {
			time.Sleep(10 * time.Millisecond)
		}
		smp, ok := s.Sample(t.Context(), clock())
		require.True(t, ok, "sample %d", i)
		got = append(got, view{Sample: smp, Readings: Of(smp)})
	}
	for i, v := range got {
		assert.Empty(t, v.Errors, "sample %d", i)
		require.NotNil(t, v.Readings, "sample %d", i)
		assert.NotNil(t, v.Activity, "sample %d", i)
		assert.NotNil(t, v.Settings, "sample %d", i)
	}
	assert.NotNil(t, got[1].Rates["xact"])
	free := s.FreeConnections(t.Context())
	assert.Positive(t, free)
	set := got[2].Settings
	require.NotNil(t, set)
	assert.LessOrEqual(t, free, set.MaxConnections-set.Reserved-1, "the sampler's own session takes a slot")
	assert.GreaterOrEqual(t, got[2].Activity.ClientBackends, got[2].Activity.Total+1)
	assert.Positive(t, got[0].MaxConnections)
	assert.Positive(t, s.OwnDBSeconds())

	rows, err := s.conn.Query(t.Context(), "SHOW transaction_read_only")
	require.NoError(t, err)
	require.Len(t, rows, 1)
	assert.Equal(t, "on", rows[0]["transaction_read_only"])
}
