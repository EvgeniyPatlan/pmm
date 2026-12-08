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
	"bufio"
	"context"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

var diskName = regexp.MustCompile(`^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+)$`)

type hostReading struct {
	t         float64
	cpu, idle *float64
	disks     map[string]float64
}

// readHost reads CPU, disk busy time, memory and swap from /proc; anything unreadable stays nil.
func (s *Sampler) readHost(_ context.Context, now float64, out *Sample) error {
	h := &Host{}
	cur := &hostReading{t: now, disks: make(map[string]float64)}

	line, err := firstLine(filepath.Join(s.procRoot, "stat"))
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

	forLines(filepath.Join(s.procRoot, "diskstats"), func(line string) {
		f := strings.Fields(line)
		if len(f) > 12 && diskName.MatchString(f[2]) {
			v, err := strconv.ParseFloat(f[12], 64)
			if err == nil {
				cur.disks[f[2]] = v
			}
		}
	})

	mem := make(map[string]float64)
	forLines(filepath.Join(s.procRoot, "meminfo"), func(line string) {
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

	prev := s.hostPrev
	s.hostPrev = cur
	if prev != nil && now > prev.t {
		if cur.cpu != nil && prev.cpu != nil && *cur.cpu > *prev.cpu {
			busy := 1 - (*cur.idle-*prev.idle)/(*cur.cpu-*prev.cpu)
			h.CPUBusy = &busy
		}
		var best *float64
		for d, ticks := range cur.disks {
			p, ok := prev.disks[d]
			if !ok || ticks < p {
				continue
			}
			b := (ticks - p) / 1000 / (now - prev.t)
			if best == nil || b > *best {
				best = &b
			}
		}
		h.DiskBusy = best
	}
	out.Host = h
	return nil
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
