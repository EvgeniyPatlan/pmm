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

// Package host reads CPU, disk, memory and swap signals of the local host from /proc.
package host

import (
	"bufio"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"

	"github.com/percona/pmm/agent/agents/atc/sample"
)

var diskName = regexp.MustCompile(`^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+)$`)

type hostReading struct {
	t         float64
	cpu, idle *float64
	disks     map[string]diskReading
}

// diskReading holds the /proc/diskstats counters of one disk: writes completed, ms spent writing, ms doing I/O.
type diskReading struct {
	writes, writeMs, busyMs float64
}

// Reader reads host signals under one /proc root and keeps the previous reading for deltas.
type Reader struct {
	procRoot string
	prev     *hostReading
}

// NewReader returns a reader of the /proc tree at procRoot.
func NewReader(procRoot string) *Reader {
	return &Reader{procRoot: procRoot}
}

// Read reads CPU, disk busy and write times, memory and swap at now (seconds); anything unreadable stays nil.
func (r *Reader) Read(now float64) (*sample.Host, error) { //nolint:gocognit,unparam // sequential reads of independent /proc sources; error kept for callers
	h := &sample.Host{}
	cur := &hostReading{t: now, disks: make(map[string]diskReading)}

	line, err := firstLine(filepath.Join(r.procRoot, "stat"))
	if err == nil {
		f := strings.Fields(line)
		if len(f) > 5 && f[0] == "cpu" {
			var total, idle float64
			for i, v := range f[1:] {
				x, _ := strconv.ParseFloat(v, 64)
				total += x
				if i == 3 || i == 4 {
					idle += x
				}
			}
			cur.cpu, cur.idle = &total, &idle
		}
	}

	forLines(filepath.Join(r.procRoot, "diskstats"), func(line string) {
		f := strings.Fields(line)
		if len(f) > 12 && diskName.MatchString(f[2]) {
			writes, err1 := strconv.ParseFloat(f[7], 64)
			writeMs, err2 := strconv.ParseFloat(f[10], 64)
			busyMs, err3 := strconv.ParseFloat(f[12], 64)
			if err1 == nil && err2 == nil && err3 == nil {
				cur.disks[f[2]] = diskReading{writes: writes, writeMs: writeMs, busyMs: busyMs}
			}
		}
	})

	mem := make(map[string]float64)
	forLines(filepath.Join(r.procRoot, "meminfo"), func(line string) {
		k, v, ok := strings.Cut(line, ":")
		if !ok {
			return
		}
		f := strings.Fields(v)
		if len(f) == 0 {
			return
		}
		x, err := strconv.ParseFloat(f[0], 64)
		if err == nil {
			mem[k] = x * 1024
		}
	})
	h.MemAvailableBytes = lookup(mem, "MemAvailable")
	h.MemTotalBytes = lookup(mem, "MemTotal")
	st, sf := lookup(mem, "SwapTotal"), lookup(mem, "SwapFree")
	if st != nil && sf != nil {
		used := *st - *sf
		h.SwapUsedBytes = &used
	}

	prev := r.prev
	r.prev = cur
	if prev != nil && now > prev.t {
		if cur.cpu != nil && prev.cpu != nil && *cur.cpu > *prev.cpu {
			busy := 1 - (*cur.idle-*prev.idle)/(*cur.cpu-*prev.cpu)
			h.CPUBusy = &busy
		}
		h.DiskBusy, h.DiskWriteLatencyMs = diskDeltas(prev.disks, cur.disks, now-prev.t)
	}
	return h, nil
}

// diskDeltas returns the busiest disk's busy share and the worst disk's ms per completed write over dt seconds;
// a counter that went backwards leaves its disk out.
func diskDeltas(prev, cur map[string]diskReading, dt float64) (*float64, *float64) {
	var busy, latency *float64
	for d, c := range cur {
		p, ok := prev[d]
		if !ok {
			continue
		}
		if c.busyMs >= p.busyMs {
			b := (c.busyMs - p.busyMs) / 1000 / dt
			if busy == nil || b > *busy {
				busy = &b
			}
		}
		writes, ms := c.writes-p.writes, c.writeMs-p.writeMs
		if writes > 0 && ms >= 0 {
			l := ms / writes
			if latency == nil || l > *latency {
				latency = &l
			}
		}
	}
	return busy, latency
}

func lookup(m map[string]float64, k string) *float64 {
	v, ok := m[k]
	if !ok {
		return nil
	}
	return &v
}

func firstLine(path string) (string, error) {
	f, err := os.Open(path) //nolint:gosec
	if err != nil {
		return "", err
	}
	defer f.Close() //nolint:errcheck
	sc := bufio.NewScanner(f)
	if sc.Scan() {
		return sc.Text(), nil
	}
	return "", sc.Err()
}

func forLines(path string, fn func(string)) {
	f, err := os.Open(path) //nolint:gosec
	if err != nil {
		return
	}
	defer f.Close() //nolint:errcheck
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		fn(sc.Text())
	}
}
