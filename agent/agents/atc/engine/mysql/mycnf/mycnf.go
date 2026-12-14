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

// Package mycnf turns the mysqld_exporter's myCnf text into a connection config for a MySQL on this host.
package mycnf

import (
	"errors"
	"fmt"
	"net"
	"strings"
	"time"

	"github.com/go-sql-driver/mysql"
	"gopkg.in/ini.v1"
)

// Parse returns a driver config for the [client] section; it refuses MySQL not on this host and TLS.
func Parse(text string) (*mysql.Config, error) {
	f, err := ini.LoadSources(ini.LoadOptions{AllowBooleanKeys: true, IgnoreInlineComment: true}, []byte(text))
	if err != nil {
		return nil, errors.New("cannot parse myCnf")
	}
	if !f.HasSection("client") {
		return nil, errors.New("myCnf has no [client] section")
	}
	s := f.Section("client")
	for _, k := range []string{"ssl-ca", "ssl-cert", "ssl-key"} {
		if s.HasKey(k) {
			return nil, errors.New("TLS connections to MySQL are not supported yet")
		}
	}

	c := mysql.NewConfig()
	c.User = s.Key("user").String()
	c.Passwd = s.Key("password").String()
	c.AllowCleartextPasswords = s.HasKey("enable-cleartext-plugin")
	c.Timeout = 2 * time.Second
	c.ReadTimeout = time.Second
	c.WriteTimeout = time.Second

	socket := s.Key("socket").String()
	if socket != "" {
		c.Net, c.Addr = "unix", socket
		return c, nil
	}
	host := s.Key("host").String()
	if host == "" {
		host = "localhost"
	}
	if !loopback(host) {
		return nil, fmt.Errorf("MySQL at %s is not on this host", host)
	}
	port := s.Key("port").MustInt(3306)
	c.Net, c.Addr = "tcp", net.JoinHostPort(strings.Trim(host, "[]"), fmt.Sprint(port))
	return c, nil
}

func loopback(host string) bool {
	if host == "localhost" {
		return true
	}
	ip := net.ParseIP(strings.Trim(host, "[]"))
	return ip != nil && ip.IsLoopback()
}
