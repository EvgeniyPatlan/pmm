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

// Package sample defines what one sampling tick measured, independent of the database engine.
package sample

// Detail is an engine's own readings of one tick.
type Detail interface {
	Size() int
}

// Host holds host signals from /proc; a field is nil when unreadable, needing a second reading, or, for the worst
// whole disk's time per completed write, when no disk completed a write in the interval.
type Host struct {
	CPUBusy, DiskBusy                               *float64
	DiskWriteLatencyMs                              *float64
	MemAvailableBytes, MemTotalBytes, SwapUsedBytes *float64
}

// Sample is what one tick measured; a field is nil when its group was not due, failed, or has no valid delta.
type Sample struct {
	Time            float64
	Duration        float64
	Mode            string
	Errors          []string
	Host            *Host
	OwnDBDelta      *float64
	UserDBDelta     *float64
	FreeConnections *int
	MaxConnections  int
	DB              Detail
}
