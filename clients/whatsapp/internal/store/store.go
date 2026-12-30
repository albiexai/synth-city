// Package store opens the connector's SQLite files with a pure Go driver, so the
// program builds with CGO_ENABLED=0.
package store

import (
	"database/sql"
	"net/url"
	"os"

	_ "modernc.org/sqlite" // the "sqlite" driver
)

// Open opens the database at the absolute path, and makes a missing file with
// mode 0600: the session gives access to the whole WhatsApp account.
//
// Every transaction takes the write lock at its start (_txlock=immediate).
// Without that, a transaction that reads and then writes can fail at once with
// "database is locked" while another one writes; busy_timeout does not help.
func Open(path string) (*sql.DB, error) {
	// An existing file keeps its mode; config.Check looks at it.
	file, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE, 0o600)
	if err != nil {
		return nil, err
	}
	if err := file.Close(); err != nil {
		return nil, err
	}
	at := url.URL{Scheme: "file", Path: path,
		RawQuery: "_txlock=immediate&_pragma=busy_timeout(5000)&_pragma=foreign_keys(1)"}
	return sql.Open("sqlite", at.String())
}
