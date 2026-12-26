package store

import (
	"database/sql"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"testing"
)

func open(t *testing.T, path string) *sql.DB {
	t.Helper()
	db, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = db.Close() })
	if _, err := db.Exec("CREATE TABLE IF NOT EXISTS seen (n INTEGER)"); err != nil {
		t.Fatal(err)
	}
	return db
}

// readThenWrite is the transaction that fails without _txlock=immediate.
func readThenWrite(db *sql.DB) error {
	tx, err := db.Begin()
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	var n int
	if err := tx.QueryRow("SELECT COUNT(*) FROM seen").Scan(&n); err != nil {
		return err
	}
	if _, err := tx.Exec("INSERT INTO seen VALUES (?)", n); err != nil {
		return err
	}
	return tx.Commit()
}

func TestConcurrentWrites(t *testing.T) {
	path := filepath.Join(t.TempDir(), "connector.db")
	handles := []*sql.DB{open(t, path), open(t, path)}
	// One writer for each handle, and no more: SQLite does not give the lock in
	// order, so with many writers one can wait past busy_timeout on a slow computer.
	const writers, each = 2, 25
	failed := make(chan error, writers*each)
	var wg sync.WaitGroup
	for w := range writers {
		wg.Go(func() {
			for range each {
				if err := readThenWrite(handles[w]); err != nil {
					failed <- err
				}
			}
		})
	}
	wg.Wait()
	if len(failed) > 0 {
		t.Fatalf("%d of %d transactions failed, the first with: %v", len(failed), writers*each, <-failed)
	}
	var distinct int
	if err := handles[0].QueryRow("SELECT COUNT(DISTINCT n) FROM seen").Scan(&distinct); err != nil {
		t.Fatal(err)
	}
	if distinct != writers*each {
		t.Fatalf("%d transactions saw their own count, want %d", distinct, writers*each)
	}
}

func TestTransactionLocksFromItsStart(t *testing.T) {
	path := filepath.Join(t.TempDir(), "connector.db")
	tx, err := open(t, path).Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = tx.Rollback() }()
	var n int
	if err := tx.QueryRow("SELECT COUNT(*) FROM seen").Scan(&n); err != nil {
		t.Fatal(err)
	}
	// A plain handle has no busy timeout, so it answers at once.
	other, err := sql.Open("sqlite", "file:"+path)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = other.Close() }()
	_, err = other.Exec("BEGIN IMMEDIATE")
	if err == nil || !strings.Contains(err.Error(), "database is locked") {
		t.Fatalf("a second writer got %v while a transaction only read, want database is locked", err)
	}
}

func TestOpenMakesAPrivateFile(t *testing.T) {
	// With no umask, only the code can narrow the mode.
	old := syscall.Umask(0)
	defer syscall.Umask(old)
	path := filepath.Join(t.TempDir(), "session.db")
	db := open(t, path)
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if mode := info.Mode().Perm(); mode != 0o600 {
		t.Fatalf("the database has mode %04o, want 0600", mode)
	}
	// The WhatsApp library refuses a database without foreign keys.
	var on bool
	if err := db.QueryRow("PRAGMA foreign_keys").Scan(&on); err != nil {
		t.Fatal(err)
	}
	if !on {
		t.Fatal("foreign keys are off")
	}
}
