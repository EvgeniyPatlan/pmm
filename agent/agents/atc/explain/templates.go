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

package explain

// Suggestions are fixed text, one per cause; "unclear" explanations carry none.
var suggestions = map[Cause]string{
	LockContention: "One session held row locks that others waited for. Run SELECT * FROM sys.innodb_lock_waits " +
		"to find the blocking transaction, check its age in information_schema.innodb_trx, and end it if safe " +
		"(KILL its blocking_pid); keep transactions short.",
	ConnectionStorm: "Connections came close to the server's limit. Check the application's pool size " +
		"and retry behaviour, or raise max_connections if the load is expected.",
	DiskSaturation: "The disk was nearly always busy. Look for large scans or sorts among the statements " +
		"below and check the disk's throughput.",
	SlowDiskWrites: "Disk writes were slow, so commits waited on fsync. Check the storage and other I/O on the host.",
	PlanRegression: "One statement took most of the database time. Run EXPLAIN on it by hand and look " +
		"for a changed plan or a missing index.",
	ReplicationLag: "The replica fell behind or stopped applying changes. Check the replica's SQL thread " +
		"errors and the source's write rate.",
	MemoryPressure: "The host ran low on available memory. Check the buffer pool size and other " +
		"processes on the host.",
}

// Suggestion is the fixed suggestion text for a cause; empty for a cause with none.
func Suggestion(c Cause) string {
	return suggestions[c]
}
