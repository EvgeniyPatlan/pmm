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

// Package guard holds the fixed burst guards of spec 7.7; learning never changes them.
package guard

import (
	"sync"
	"time"
)

// Name names a guard.
type Name string

// Guards.
const (
	Length      Name = "length"
	Cooldown    Name = "cooldown"
	Rate        Name = "rate"
	Host        Name = "host"
	Connections Name = "connections"
	Backoff     Name = "backoff"
	Memory      Name = "memory"
	CPU         Name = "cpu"
	Fault       Name = "fault"
	Services    Name = "services"
)

const (
	maxLength        = 5 * time.Minute
	cooldown         = 15 * time.Minute
	burstsPerHour    = 2
	startFreeConns   = 4
	stopFreeConns    = 2
	maxScrapeShare   = 0.5
	maxDBTimeShare   = 0.02
	maxRSS           = 64 << 20
	maxAgentCPUShare = 0.02
	maxServices      = 8
	lowerAfter       = 30 * time.Second
)

// BurstState is what a running burst measured.
type BurstState struct {
	Service            string
	Started            time.Time
	SlowestScrapeShare float64
	ScrapeTimeouts     int
	DBTimeShare        float64
	FreeConns          int
	RSS                int64
}

// Guards decides whether a burst may start or must stop; it is safe for concurrent use.
type Guards struct {
	clock func() time.Time

	mu      sync.Mutex
	active  string
	starts  map[string][]time.Time
	stopped map[string]time.Time
	lastBad map[Name]time.Time
	faulted bool
	tooMany bool
}

// New returns guards reading time from clock.
func New(clock func() time.Time) *Guards {
	return &Guards{
		clock:   clock,
		starts:  make(map[string][]time.Time),
		stopped: make(map[string]time.Time),
		lastBad: make(map[Name]time.Time),
	}
}

// Fault disables bursts until the agent restarts.
func (g *Guards) Fault() {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.faulted = true
}

// Admit returns the services that may be watched: the first 8.
func (g *Guards) Admit(services []string) []string {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.tooMany = len(services) > maxServices
	return services[:min(len(services), maxServices)]
}

// MayStart says whether a burst for service may start, or which guard blocks it.
func (g *Guards) MayStart(service string, freeConns int, rss int64, agentCPUShare float64) (bool, Name) {
	g.mu.Lock()
	defer g.mu.Unlock()
	now := g.clock()
	measured := []struct {
		name Name
		bad  bool
	}{
		{Connections, freeConns < startFreeConns},
		{Memory, rss > maxRSS},
		{CPU, agentCPUShare > maxAgentCPUShare},
	}
	for _, m := range measured {
		if m.bad {
			g.lastBad[m.name] = now
		}
	}
	block := func(n Name) (bool, Name) {
		g.lastBad[n] = now
		return false, n
	}
	if g.faulted {
		return false, Fault
	}
	if g.active != "" {
		return block(Host)
	}
	stopped, ok := g.stopped[service]
	if ok && now.Sub(stopped) < cooldown {
		return block(Cooldown)
	}
	recent := g.starts[service][:0:0]
	for _, s := range g.starts[service] {
		if now.Sub(s) < time.Hour {
			recent = append(recent, s)
		}
	}
	g.starts[service] = recent
	if len(recent) >= burstsPerHour {
		return block(Rate)
	}
	for _, m := range measured {
		if g.held(m.name, now) {
			return false, m.name
		}
	}
	return true, ""
}

func (g *Guards) held(n Name, now time.Time) bool {
	t, ok := g.lastBad[n]
	return ok && now.Sub(t) < lowerAfter
}

// MustStop says whether a running burst must stop, and which guard stops it.
func (g *Guards) MustStop(b BurstState) (bool, Name) {
	g.mu.Lock()
	defer g.mu.Unlock()
	now := g.clock()
	var why Name
	switch {
	case g.faulted:
		return true, Fault
	case now.Sub(b.Started) >= maxLength:
		why = Length
	case b.FreeConns < stopFreeConns:
		why = Connections
	case b.SlowestScrapeShare > maxScrapeShare, b.ScrapeTimeouts > 0, b.DBTimeShare > maxDBTimeShare:
		why = Backoff
	case b.RSS > maxRSS:
		why = Memory
	default:
		return false, ""
	}
	g.lastBad[why] = now
	return true, why
}

// Trip shows guard n as active for the next 30 s.
func (g *Guards) Trip(n Name) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.lastBad[n] = g.clock()
}

// Started records that a burst for service started.
func (g *Guards) Started(service string) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.active = service
	g.starts[service] = append(g.starts[service], g.clock())
}

// Stopped records that the burst for service stopped; its cooldown starts now.
func (g *Guards) Stopped(service string) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.active == service {
		g.active = ""
	}
	g.stopped[service] = g.clock()
}

// Active returns the guards that blocked or stopped something within the last 30 s, plus the lasting ones.
func (g *Guards) Active() map[Name]bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	now := g.clock()
	out := make(map[Name]bool)
	for n := range g.lastBad {
		if g.held(n, now) {
			out[n] = true
		}
	}
	if g.faulted {
		out[Fault] = true
	}
	if g.tooMany {
		out[Services] = true
	}
	return out
}
