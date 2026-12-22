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

// Package dsn parses the postgres_exporter DSN and builds the connection string of Incident Capture's read-only sampler session.
package dsn

import (
	"errors"
	"net"
	"net/url"
	"strconv"
	"strings"
	"unicode"

	"github.com/lib/pq"
)

const (
	defaultPort     = 5432
	defaultDatabase = "postgres"
	sessionOptions  = "-c default_transaction_read_only=on -c statement_timeout=200 -c lock_timeout=100"
)

var (
	errNotPostgres = errors.New("not a postgres URL")
	errInvalidDSN  = errors.New("invalid DSN")
	errInvalidPort = errors.New("invalid port")
	errNotLocal    = errors.New("not a local host")
	errTLS         = errors.New("TLS is not supported")
	errCredentials = errors.New("invalid character in credentials")
	errUnsupported = errors.New("unsupported connection parameter")
)

// Conn is a validated local PostgreSQL connection target.
type Conn struct {
	User     string
	Password string
	Host     string
	Port     int
	Database string
	Socket   bool
}

// Parse validates a postgres_exporter DSN and returns the local connection it describes.
func Parse(raw string) (Conn, error) {
	u, err := url.Parse(raw)
	if err != nil {
		return Conn{}, errInvalidDSN
	}
	if u.Scheme != "postgres" && u.Scheme != "postgresql" {
		return Conn{}, errNotPostgres
	}

	query := u.Query()
	err = checkNoTLS(query)
	if err != nil {
		return Conn{}, err
	}

	for _, key := range []string{"hostaddr", "service"} {
		if query.Has(key) {
			return Conn{}, errUnsupported
		}
	}

	host := u.Hostname()
	queryHost := query.Get("host")
	if queryHost != "" {
		host = queryHost
	}
	socket := strings.HasPrefix(host, "/")
	if (!socket && !isLoopback(host)) || strings.ContainsFunc(host, isHostBreaker) {
		return Conn{}, errNotLocal
	}

	port, err := parsePort(u.Port())
	if err != nil {
		return Conn{}, err
	}

	database := strings.TrimPrefix(u.Path, "/")
	if database == "" {
		database = defaultDatabase
	}

	password, _ := u.User.Password()

	user := u.User.Username()
	for _, v := range []string{user, password, database} {
		if strings.ContainsFunc(v, unicode.IsControl) {
			return Conn{}, errCredentials
		}
	}

	c := Conn{
		User:     user,
		Password: password,
		Host:     host,
		Port:     port,
		Database: database,
		Socket:   socket,
	}
	err = c.verify()
	if err != nil {
		return Conn{}, err
	}

	return c, nil
}

func isHostBreaker(r rune) bool {
	return r == ',' || unicode.IsSpace(r) || unicode.IsControl(r)
}

func (c Conn) verify() error {
	cfg, err := pq.NewConfig(c.ConnString())
	if err != nil {
		return errInvalidDSN
	}
	if cfg.Hostaddr.IsValid() || len(cfg.Multi) > 0 || cfg.Service != "" || cfg.SSLMode != pq.SSLModeDisable {
		return errNotLocal
	}
	if cfg.Host != c.Host || cfg.User != c.User || cfg.Password != c.Password || cfg.Database != c.Database {
		return errInvalidDSN
	}
	if !c.Socket && !isLoopback(cfg.Host) {
		return errNotLocal
	}

	return nil
}

// ConnString returns a lib/pq key/value connection string for a read-only session.
func (c Conn) ConnString() string {
	pairs := [][2]string{
		{"host", c.Host},
		{"port", strconv.Itoa(c.Port)},
		{"user", c.User},
		{"password", c.Password},
		{"dbname", c.Database},
		{"sslmode", "disable"},
		{"connect_timeout", "2"},
		{"application_name", "pmm-atc"},
		{"options", sessionOptions},
	}

	parts := make([]string, 0, len(pairs))
	for _, p := range pairs {
		parts = append(parts, p[0]+"="+quote(p[1]))
	}

	return strings.Join(parts, " ")
}

func checkNoTLS(query url.Values) error {
	for _, key := range []string{"sslrootcert", "sslcert", "sslkey", "sslpassword"} {
		if query.Has(key) {
			return errTLS
		}
	}
	if query.Get("sslmode") != "disable" {
		return errTLS
	}

	return nil
}

func isLoopback(host string) bool {
	if host == "localhost" {
		return true
	}
	ip := net.ParseIP(host)

	return ip != nil && ip.IsLoopback()
}

func parsePort(s string) (int, error) {
	if s == "" {
		return defaultPort, nil
	}
	port, err := strconv.Atoi(s)
	if err != nil || port < 1 || port > 65535 {
		return 0, errInvalidPort
	}

	return port, nil
}

func quote(v string) string {
	r := strings.NewReplacer(`\`, `\\`, `'`, `\'`)

	return "'" + r.Replace(v) + "'"
}
