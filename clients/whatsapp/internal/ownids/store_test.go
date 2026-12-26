package ownids

import (
	"context"
	"database/sql"
	"fmt"
	"path/filepath"
	"testing"
	"time"

	"synth.local/whatsapp/internal/store"
)

var ctx = context.Background()

func open(t *testing.T, path string, newID func() string) (*Store, *sql.DB) {
	t.Helper()
	db, err := store.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = db.Close() })
	s, err := New(ctx, db, newID)
	if err != nil {
		t.Fatal(err)
	}
	return s, db
}

func counter() func() string {
	n := 0
	return func() string { n++; return fmt.Sprint("ID", n) }
}

func reserve(t *testing.T, s *Store, key, want string) {
	t.Helper()
	if id, err := s.Reserve(ctx, key); err != nil || id != want {
		t.Fatalf("Reserve(%q) = %q, %v; want %q", key, id, err, want)
	}
}

func ours(t *testing.T, s *Store, id string, want bool) {
	t.Helper()
	if got, err := s.IsOurs(ctx, id); err != nil || got != want {
		t.Fatalf("IsOurs(%q) = %v, %v; want %v", id, got, err, want)
	}
}

func TestSameKeyGetsSameId(t *testing.T) {
	path := filepath.Join(t.TempDir(), "connector.db")
	newID := counter()
	s, _ := open(t, path, newID)
	reserve(t, s, "7", "ID1")
	reserve(t, s, "7", "ID1")
	// A second connection sees the id while the first is still open: it was
	// committed before Reserve returned.
	again, _ := open(t, path, newID)
	ours(t, again, "ID1", true)
	reserve(t, again, "7", "ID1")
	ours(t, again, "ID2", false) // made for the repeats, and never saved
}

func TestReservedIDIsSyncedOnItsConnection(t *testing.T) {
	s, db := open(t, filepath.Join(t.TempDir(), "connector.db"), counter())
	db.SetMaxOpenConns(1) // Reserve and the look below share one connection
	if _, err := db.Exec("PRAGMA synchronous=OFF"); err != nil {
		t.Fatal(err)
	}
	reserve(t, s, "7", "ID1")
	var level int
	if err := db.QueryRow("PRAGMA synchronous").Scan(&level); err != nil || level != 3 {
		t.Fatalf("synchronous = %d, %v; want 3 (EXTRA)", level, err)
	}
}

func TestEmptyKeyOrIDIsRefused(t *testing.T) {
	// The library makes an id of its own for an empty one, and that id would
	// not be known as ours.
	s, _ := open(t, filepath.Join(t.TempDir(), "connector.db"), func() string { return "" })
	if _, err := s.Reserve(ctx, "7"); err == nil {
		t.Error("an empty id was reserved")
	}
	s, _ = open(t, filepath.Join(t.TempDir(), "connector.db"), counter())
	if _, err := s.Reserve(ctx, ""); err == nil {
		t.Error("an empty key got an id")
	}
}

func TestLookupErrorIsReported(t *testing.T) {
	s, db := open(t, filepath.Join(t.TempDir(), "connector.db"), counter())
	reserve(t, s, "7", "ID1")
	if err := db.Close(); err != nil {
		t.Fatal(err)
	}
	if ours, err := s.IsOurs(ctx, "ID1"); err == nil {
		t.Errorf("IsOurs on a closed database = %v without an error", ours)
	}
}

func TestIdsAreKeptFor40Days(t *testing.T) {
	s, _ := open(t, filepath.Join(t.TempDir(), "connector.db"), counter())
	start := time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)
	s.now = func() time.Time { return start }
	reserve(t, s, "old", "ID1")
	s.now = func() time.Time { return start.Add(40 * 24 * time.Hour) }
	reserve(t, s, "new", "ID2")
	ours(t, s, "ID1", true)
	s.now = func() time.Time { return start.Add(40*24*time.Hour + time.Second) }
	reserve(t, s, "newer", "ID3")
	ours(t, s, "ID1", false)
	ours(t, s, "ID2", true)
}
