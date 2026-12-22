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

// Package explain holds the shape of an incident's explanation (spec 7.8): a cause from a fixed list, evidence,
// a confidence and, unless unclear, a text-only suggestion. EXPLAIN is never run.
package explain

// Cause is exported as a metric label, so it comes from this fixed list.
type Cause string

// Causes.
const (
	LockContention  Cause = "lock_contention"
	ConnectionStorm Cause = "connection_storm"
	DiskSaturation  Cause = "disk_saturation"
	SlowDiskWrites  Cause = "slow_disk_writes"
	PlanRegression  Cause = "plan_regression"
	ReplicationLag  Cause = "replication_lag"
	MemoryPressure  Cause = "memory_pressure"
	Unknown         Cause = "unknown"
	LongTransaction Cause = "long_transaction"
	TempFiles       Cause = "temp_files"
)

// Confidence of an explanation.
type Confidence string

// Confidences.
const (
	Clear   Confidence = "clear"
	Likely  Confidence = "likely"
	Unclear Confidence = "unclear"
)

// Role of a statement in an incident's evidence; it is exported as a metric label, so it comes from this fixed list.
type Role string

// Roles.
const (
	Blocker Role = "blocker"
	Waiter  Role = "waiter"
	Top     Role = "top"
)

// IdleInTransaction is the text of the blocker row when the blocker was idle and none of its statements was read;
// that row has an empty digest.
const IdleInTransaction = "idle in transaction"

// Query is one statement named as evidence: its digest and normalized digest text, never session details.
// Seconds is the statement time in the window for Top, and the longest wait for Waiter. For Blocker it is how long
// the blocking transaction was known to be open: the longest of its age, its statement's run time and the span the
// lock waits were seen. The Blocker row names the statement the blocker was running, else the last statement of its
// open transaction, else it has no digest and the text IdleInTransaction.
type Query struct {
	Role    Role
	Digest  string
	Text    string
	Seconds float64
}

// Explanation is what the record says about one incident; BlockingSessions are for the local command only.
// Queries holds at most 10 statements: the blocker, up to 3 waiter digests, then the top digests.
type Explanation struct {
	Cause            Cause
	Confidence       Confidence
	Evidence         []string
	Suggestion       string
	Digests          []string
	Queries          []Query
	BlockingSessions []uint64
}

// Baseline holds the normals an explanation compares the record with; a field is nil when unknown.
type Baseline struct {
	DiskWriteMs *float64
}
