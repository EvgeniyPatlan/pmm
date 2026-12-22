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

package host

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func approx(t *testing.T, want float64, got *float64) {
	t.Helper()
	require.NotNil(t, got)
	assert.InDelta(t, want, *got, 1e-9)
}

func TestMissingProcLeavesSignalsNil(t *testing.T) {
	r := NewReader(filepath.Join(t.TempDir(), "no-proc"))
	h, err := r.Read(0)
	require.NoError(t, err)
	require.NotNil(t, h)
	assert.Nil(t, h.CPUBusy)
	assert.Nil(t, h.DiskBusy)
	assert.Nil(t, h.MemAvailableBytes)
	assert.Nil(t, h.SwapUsedBytes)
}

func TestHostSignalsFromProc(t *testing.T) {
	dir := t.TempDir()
	write := func(name, text string) {
		require.NoError(t, os.WriteFile(filepath.Join(dir, name), []byte(text), 0o600))
	}
	write("meminfo", "MemTotal:  4096 kB\nMemAvailable:    2048 kB\nSwapTotal:  1000 kB\nSwapFree:  400 kB\n")
	write("stat", "cpu  100 0 100 800 0 0 0 0 0 0\n")
	write("diskstats", "   8       0 sda 1 0 1 0 1 0 1 0 0 100 0 0 0 0 0 0 0\n")
	r := NewReader(dir)
	first, err := r.Read(0)
	require.NoError(t, err)
	approx(t, 2048*1024, first.MemAvailableBytes)
	approx(t, 4096*1024, first.MemTotalBytes)
	approx(t, 600*1024, first.SwapUsedBytes)
	assert.Nil(t, first.CPUBusy)
	write("stat", "cpu  150 0 150 900 0 0 0 0 0 0\n")
	write("diskstats", "   8       0 sda 1 0 1 0 1 0 1 0 0 600 0 0 0 0 0 0 0\n")
	second, err := r.Read(5)
	require.NoError(t, err)
	approx(t, 0.5, second.CPUBusy)
	approx(t, 0.1, second.DiskBusy)
}

func TestDiskWriteLatencyFromProc(t *testing.T) {
	dir := t.TempDir()
	write := func(text string) {
		require.NoError(t, os.WriteFile(filepath.Join(dir, "diskstats"), []byte(text), 0o600))
	}
	write("   8       0 sda 10 0 80 5 1000 0 8000 500 0 100 0 0 0 0 0 0 0\n" +
		"   8       1 sda1 10 0 80 5 1000 0 8000 500 0 100 0 0 0 0 0 0 0\n" +
		" 259       0 nvme0n1 10 0 80 5 2000 0 9000 900 0 100 0 0 0 0 0 0 0\n" +
		"   8      16 sdb 10 0 80 5 300 0 2000 90 0 100 0 0 0 0 0 0 0\n")
	r := NewReader(dir)
	first, err := r.Read(0)
	require.NoError(t, err)
	assert.Nil(t, first.DiskWriteLatencyMs, "the first read has no interval")

	write("   8       0 sda 10 0 80 5 1100 0 8800 550 0 600 0 0 0 0 0 0 0\n" +
		"   8       1 sda1 10 0 80 5 1001 0 8008 9500 0 600 0 0 0 0 0 0 0\n" +
		" 259       0 nvme0n1 10 0 80 5 2400 0 9400 2900 0 600 0 0 0 0 0 0 0\n" +
		"   8      16 sdb 10 0 80 5 300 0 2000 90 0 600 0 0 0 0 0 0 0\n")
	second, err := r.Read(5)
	require.NoError(t, err)
	approx(t, 5, second.DiskWriteLatencyMs)

	write("   8       0 sda 10 0 80 5 1100 0 8800 550 0 700 0 0 0 0 0 0 0\n" +
		" 259       0 nvme0n1 10 0 80 5 2400 0 9400 2900 0 700 0 0 0 0 0 0 0\n")
	third, err := r.Read(10)
	require.NoError(t, err)
	assert.Nil(t, third.DiskWriteLatencyMs, "no disk completed a write in the interval")
}
