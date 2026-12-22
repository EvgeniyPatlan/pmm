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

package guard

import (
	"fmt"
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
)

const mib = 1 << 20

type clock struct{ t time.Time }

func (c *clock) now() time.Time             { return c.t }
func (c *clock) add(d time.Duration)        { c.t = c.t.Add(d) }
func newClock() *clock                      { return &clock{t: time.Unix(1_800_000_000, 0)} }
func ok(g *Guards, svc string) (bool, Name) { return g.MayStart(svc, 10, 30*mib, 0.005) }

func run(c *clock, g *Guards, svc string, d time.Duration) {
	g.Started(svc)
	c.add(d)
	g.Stopped(svc)
}

func TestBurstLengthIsFiveMinutes(t *testing.T) {
	c := newClock()
	g := New(c.now)
	g.Started("db1")
	c.add(299 * time.Second)
	stop, _ := g.MustStop(BurstState{Service: "db1", Started: c.t.Add(-299 * time.Second), FreeConns: 10})
	assert.False(t, stop)
	c.add(time.Second)
	stop, why := g.MustStop(BurstState{Service: "db1", Started: c.t.Add(-300 * time.Second), FreeConns: 10})
	assert.True(t, stop)
	assert.Equal(t, Length, why)
}

func TestCooldownIsFifteenMinutes(t *testing.T) {
	c := newClock()
	g := New(c.now)
	run(c, g, "db1", time.Minute)
	c.add(899 * time.Second)
	start, why := ok(g, "db1")
	assert.False(t, start)
	assert.Equal(t, Cooldown, why)
	c.add(time.Second)
	start, _ = ok(g, "db1")
	assert.True(t, start)
}

func TestThirdBurstInAnHourBlocked(t *testing.T) {
	c := newClock()
	g := New(c.now)
	run(c, g, "db1", time.Minute)
	c.add(15 * time.Minute)
	run(c, g, "db1", time.Minute)
	c.add(15 * time.Minute)
	start, why := ok(g, "db1")
	assert.False(t, start)
	assert.Equal(t, Rate, why)
	c.add(28 * time.Minute)
	start, _ = ok(g, "db1")
	assert.True(t, start, "the first burst left the hour")
}

func TestSecondHostBurstBlocked(t *testing.T) {
	c := newClock()
	g := New(c.now)
	g.Started("db1")
	start, why := ok(g, "db2")
	assert.False(t, start)
	assert.Equal(t, Host, why)
	g.Stopped("db1")
	start, _ = ok(g, "db2")
	assert.True(t, start)
}

func TestConnections(t *testing.T) {
	c := newClock()
	g := New(c.now)
	start, why := g.MayStart("db1", 3, 30*mib, 0)
	assert.False(t, start)
	assert.Equal(t, Connections, why)
	c.add(time.Minute)
	start, _ = g.MayStart("db1", 4, 30*mib, 0)
	assert.True(t, start)
	stop, _ := g.MustStop(BurstState{Service: "db1", Started: c.t, FreeConns: 2})
	assert.False(t, stop)
	stop, why = g.MustStop(BurstState{Service: "db1", Started: c.t, FreeConns: 1})
	assert.True(t, stop)
	assert.Equal(t, Connections, why)
}

func TestBackoff(t *testing.T) {
	g := New(newClock().now)
	for _, b := range []BurstState{
		{Service: "db1", FreeConns: 10, SlowestScrapeShare: 0.51},
		{Service: "db1", FreeConns: 10, ScrapeTimeouts: 1},
		{Service: "db1", FreeConns: 10, DBTimeShare: 0.021},
	} {
		b.Started = g.clock()
		stop, why := g.MustStop(b)
		assert.True(t, stop, "%+v", b)
		assert.Equal(t, Backoff, why)
	}
	stop, _ := g.MustStop(BurstState{Service: "db1", Started: g.clock(), FreeConns: 10, SlowestScrapeShare: 0.5, DBTimeShare: 0.02})
	assert.False(t, stop)
}

func TestMemory(t *testing.T) {
	g := New(newClock().now)
	stop, why := g.MustStop(BurstState{Service: "db1", Started: g.clock(), FreeConns: 10, RSS: 64*mib + 1})
	assert.True(t, stop)
	assert.Equal(t, Memory, why)
	start, why := g.MayStart("db2", 10, 65*mib, 0)
	assert.False(t, start)
	assert.Equal(t, Memory, why)
}

func TestCPU(t *testing.T) {
	g := New(newClock().now)
	start, why := g.MayStart("db1", 10, 30*mib, 0.021)
	assert.False(t, start)
	assert.Equal(t, CPU, why)
}

func TestFaultDisablesUntilRestart(t *testing.T) {
	c := newClock()
	g := New(c.now)
	g.Fault()
	c.add(24 * time.Hour)
	start, why := ok(g, "db1")
	assert.False(t, start)
	assert.Equal(t, Fault, why)
	stop, why := g.MustStop(BurstState{Service: "db1", Started: c.t, FreeConns: 10})
	assert.True(t, stop)
	assert.Equal(t, Fault, why)
	assert.True(t, g.Active()[Fault])
}

func TestNinthServiceRefused(t *testing.T) {
	g := New(newClock().now)
	var names []string
	for i := range 9 {
		names = append(names, fmt.Sprintf("db%d", i))
	}
	got := g.Admit(names)
	assert.Equal(t, names[:8], got)
	assert.True(t, g.Active()[Services])
	assert.Equal(t, names[:3], g.Admit(names[:3]))
	assert.False(t, g.Active()[Services])
}

func TestLoweringWaits30s(t *testing.T) {
	c := newClock()
	g := New(c.now)
	start, why := g.MayStart("db1", 10, 30*mib, 0.05)
	assert.False(t, start)
	assert.Equal(t, CPU, why)
	assert.True(t, g.Active()[CPU], "raising is immediate")
	c.add(29 * time.Second)
	start, why = ok(g, "db1")
	assert.False(t, start)
	assert.Equal(t, CPU, why)
	assert.True(t, g.Active()[CPU])
	c.add(time.Second)
	start, _ = ok(g, "db1")
	assert.True(t, start)
	assert.False(t, g.Active()[CPU])
}

func TestTripShowsGuardForThirtySeconds(t *testing.T) {
	c := newClock()
	g := New(c.now)
	g.Trip(Memory)
	assert.True(t, g.Active()[Memory])
	c.add(29 * time.Second)
	assert.True(t, g.Active()[Memory])
	c.add(2 * time.Second)
	assert.False(t, g.Active()[Memory])
}
