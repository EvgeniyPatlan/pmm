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

package mycnf

import (
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func TestSocket(t *testing.T) {
	c, err := Parse("[client]\nuser=pmm\npassword=p\nsocket=/var/run/mysqld/mysqld.sock\n")
	require.NoError(t, err)
	assert.Equal(t, "unix", c.Net)
	assert.Equal(t, "/var/run/mysqld/mysqld.sock", c.Addr)
	assert.Equal(t, "pmm", c.User)
	assert.Equal(t, "p", c.Passwd)
}

func TestLoopback(t *testing.T) {
	for _, host := range []string{"127.0.0.1", "localhost", "::1"} {
		c, err := Parse("[client]\nhost=" + host + "\nport=3307\nuser=pmm\npassword=p\n")
		require.NoError(t, err, host)
		assert.Equal(t, "tcp", c.Net)
		assert.Contains(t, c.Addr, "3307")
	}
}

func TestDefaultPort(t *testing.T) {
	c, err := Parse("[client]\nhost=127.0.0.1\nuser=pmm\n")
	require.NoError(t, err)
	assert.Equal(t, "127.0.0.1:3306", c.Addr)
}

func TestRemoteHostRefused(t *testing.T) {
	_, err := Parse("[client]\nhost=db.example.com\nport=3306\nuser=pmm\npassword=p\n")
	require.Error(t, err)
	assert.Contains(t, err.Error(), "not on this host")
}

func TestTLSRefused(t *testing.T) {
	_, err := Parse("[client]\nhost=127.0.0.1\nuser=pmm\nssl-ca=/x/tlsCa\n")
	require.Error(t, err)
	assert.Contains(t, err.Error(), "TLS")
}

func TestSetsTimeouts(t *testing.T) {
	c, err := Parse("[client]\nhost=127.0.0.1\nuser=pmm\n")
	require.NoError(t, err)
	assert.Equal(t, 2*time.Second, c.Timeout)
	assert.Equal(t, time.Second, c.ReadTimeout)
	assert.Equal(t, time.Second, c.WriteTimeout)
}

func TestCleartextPlugin(t *testing.T) {
	c, err := Parse("[client]\nhost=127.0.0.1\nuser=pmm\nenable-cleartext-plugin\n")
	require.NoError(t, err)
	assert.True(t, c.AllowCleartextPasswords)
}

func TestNoClientSection(t *testing.T) {
	_, err := Parse("[mysqld]\nport=3306\n")
	assert.Error(t, err)
}

func TestErrorNeverHoldsThePassword(t *testing.T) {
	_, err := Parse("[client]\nhost=db.example.com\nuser=pmm\npassword=sekret-value\n")
	require.Error(t, err)
	assert.NotContains(t, err.Error(), "sekret-value")
}
