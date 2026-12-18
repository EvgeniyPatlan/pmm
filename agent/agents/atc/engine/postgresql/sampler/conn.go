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
	"context"
	"database/sql"
	"fmt"

	"github.com/percona/pmm/agent/agents/atc/engine/postgresql/dsn"
)

// Row is one result row by column alias; a NULL column holds nil.
type Row map[string]any

// Conn is the one connection the sampler holds.
type Conn interface {
	Query(ctx context.Context, q string, args ...any) ([]Row, error)
	Close() error
}

// Dialer opens the sampler's connection.
type Dialer func(ctx context.Context) (Conn, error)

// PostgresDialer opens a single dedicated read-only connection described by c.
func PostgresDialer(c dsn.Conn) Dialer {
	return func(ctx context.Context) (Conn, error) {
		db, err := sql.Open("postgres", c.ConnString())
		if err != nil {
			return nil, fmt.Errorf("cannot configure the PostgreSQL connection: %w", err)
		}
		db.SetMaxOpenConns(1)
		db.SetMaxIdleConns(1)
		conn, err := db.Conn(ctx)
		if err != nil {
			_ = db.Close()
			return nil, err
		}
		return &sqlConn{db: db, conn: conn}, nil
	}
}

type sqlConn struct {
	db   *sql.DB
	conn *sql.Conn
}

func (c *sqlConn) Query(ctx context.Context, q string, args ...any) ([]Row, error) {
	rows, err := c.conn.QueryContext(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close() //nolint:errcheck
	cols, err := rows.Columns()
	if err != nil {
		return nil, err
	}
	var out []Row
	for rows.Next() {
		vals := make([]any, len(cols))
		ptrs := make([]any, len(cols))
		for i := range vals {
			ptrs[i] = &vals[i]
		}
		err = rows.Scan(ptrs...)
		if err != nil {
			return nil, err
		}
		r := make(Row, len(cols))
		for i, col := range cols {
			r[col] = vals[i]
		}
		out = append(out, r)
	}
	return out, rows.Err()
}

func (c *sqlConn) Close() error {
	_ = c.conn.Close()
	return c.db.Close()
}
