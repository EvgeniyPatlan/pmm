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

package dsn

import (
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func TestParse(t *testing.T) {
	t.Parallel()

	tests := []struct {
		name string
		raw  string
		want Conn
	}{
		{
			"tcp ipv4",
			"postgres://pmm:p%40ss@127.0.0.1:5432/postgres?sslmode=disable",
			Conn{User: "pmm", Password: "p@ss", Host: "127.0.0.1", Port: 5432, Database: "postgres"},
		},
		{
			"unix socket",
			"postgres://pmm:x@/postgres?host=/var/run/postgresql&sslmode=disable",
			Conn{User: "pmm", Password: "x", Host: "/var/run/postgresql", Port: 5432, Database: "postgres", Socket: true},
		},
		{
			"ipv6 loopback",
			"postgres://pmm:x@[::1]:5433/postgres?sslmode=disable",
			Conn{User: "pmm", Password: "x", Host: "::1", Port: 5433, Database: "postgres"},
		},
		{
			"localhost default port",
			"postgres://pmm:x@localhost/postgres?sslmode=disable",
			Conn{User: "pmm", Password: "x", Host: "localhost", Port: 5432, Database: "postgres"},
		},
		{
			"postgresql scheme and default database",
			"postgresql://pmm:x@127.0.0.1:5432?sslmode=disable",
			Conn{User: "pmm", Password: "x", Host: "127.0.0.1", Port: 5432, Database: "postgres"},
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()

			got, err := Parse(tc.raw)
			require.NoError(t, err)
			assert.Equal(t, tc.want, got)
		})
	}
}

func TestParseRefused(t *testing.T) {
	t.Parallel()

	tests := []struct {
		name string
		raw  string
		want string
	}{
		{"remote host", "postgres://pmm:x@10.0.0.5:5432/postgres?sslmode=disable", "not a local host"},
		{"no host", "postgres://pmm:x@/postgres?sslmode=disable", "not a local host"},
		{"sslmode require", "postgres://pmm:x@127.0.0.1:5432/postgres?sslmode=require", "TLS is not supported"},
		{"no sslmode", "postgres://pmm:x@127.0.0.1:5432/postgres", "TLS is not supported"},
		{
			"sslrootcert",
			"postgres://pmm:x@127.0.0.1:5432/postgres?sslmode=disable&sslrootcert=/etc/ca.pem",
			"TLS is not supported",
		},
		{"sslkey", "postgres://pmm:x@127.0.0.1/postgres?sslmode=disable&sslkey=k", "TLS is not supported"},
		{"sslcert", "postgres://pmm:x@127.0.0.1/postgres?sslmode=disable&sslcert=c", "TLS is not supported"},
		{"sslpassword", "postgres://pmm:x@127.0.0.1/postgres?sslmode=disable&sslpassword=s", "TLS is not supported"},
		{"mysql", "mysql://pmm:x@127.0.0.1:3306/db", "not a postgres URL"},
		{"not a url", "host=127.0.0.1 password=x", "not a postgres URL"},
		{"bad port", "postgres://pmm:x@127.0.0.1:99999/postgres?sslmode=disable", "invalid port"},
		{"malformed", "postgres://pmm:x@127.0.0.1:abc/postgres?sslmode=disable", "invalid DSN"},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()

			_, err := Parse(tc.raw)
			require.Error(t, err)
			assert.Contains(t, err.Error(), tc.want)
		})
	}
}

func TestParseErrorHidesSecret(t *testing.T) {
	t.Parallel()

	raws := []string{
		"postgres://pmmuser:hunter2@10.0.0.5:5432/postgres?sslmode=disable",
		"postgres://pmmuser:hunter2@127.0.0.1:5432/postgres?sslmode=require",
		"postgres://pmmuser:hunter2@127.0.0.1:5432/postgres",
		"postgres://pmmuser:hunter2@127.0.0.1:5432/postgres?sslmode=disable&sslrootcert=/ca.pem",
		"mysql://pmmuser:hunter2@127.0.0.1:3306/db",
		"postgres://pmmuser:hunter2@127.0.0.1:99999/postgres?sslmode=disable",
		"postgres://pmmuser:hunter2@127.0.0.1:abc/postgres?sslmode=disable",
	}
	for _, raw := range raws {
		_, err := Parse(raw)
		require.Error(t, err, raw)
		assert.NotContains(t, err.Error(), "hunter2")
		assert.NotContains(t, err.Error(), "pmmuser")
		assert.NotContains(t, err.Error(), "postgres://")
		assert.NotContains(t, err.Error(), "x@")
	}
}

func TestConnString(t *testing.T) {
	t.Parallel()

	c := Conn{User: "pmm", Password: `a'b\c`, Host: "127.0.0.1", Port: 5432, Database: "postgres"}
	got := c.ConnString()

	assert.Contains(t, got, "sslmode=disable")
	assert.Contains(t, got, "connect_timeout=2")
	assert.Contains(t, got, "application_name=pmm-atc")
	assert.Contains(t, got, "host=127.0.0.1")
	assert.Contains(t, got, "port=5432")
	assert.Contains(t, got, "dbname=postgres")
	assert.Contains(t, got, "user=pmm")
	assert.Contains(t, got, `password='a\'b\\c'`)
	assert.Contains(t, got, "options='-c default_transaction_read_only=on -c statement_timeout=200 -c lock_timeout=100'")
}

func TestConnStringSocket(t *testing.T) {
	t.Parallel()

	c := Conn{User: "pmm", Host: "/var/run/postgresql", Port: 5432, Database: "postgres", Socket: true}
	assert.Contains(t, c.ConnString(), "host=/var/run/postgresql")
}
