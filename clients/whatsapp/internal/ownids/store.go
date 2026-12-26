// Package ownids keeps the ids of the messages that the connector sends. With
// the owner's own number, a reply and a message of the owner come from the same
// account, and only the id tells them apart.
package ownids

import (
	"context"
	"database/sql"
	"errors"
	"time"
)

// keep is how long an id stays. The trial has not confirmed how late WhatsApp
// can give a message again.
const keep = 40 * 24 * time.Hour

// Store holds the ids in a database that store.Open opened.
type Store struct {
	db    *sql.DB
	newID func() string // makes a WhatsApp message id
	now   func() time.Time
}

// New makes the table if it is missing.
func New(ctx context.Context, db *sql.DB, newID func() string) (*Store, error) {
	_, err := db.ExecContext(ctx, `CREATE TABLE IF NOT EXISTS own_ids (
		part_key TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL)`)
	if err != nil {
		return nil, err
	}
	return &Store{db: db, newID: newID, now: time.Now}, nil
}

// Reserve gives the id to send with. The key of a reply part is its part id, so
// a second send of the part has the same id. The id is saved and synced before
// Reserve returns: send only after that.
func (s *Store) Reserve(ctx context.Context, key string) (string, error) {
	made := s.newID()
	if key == "" || made == "" {
		return "", errors.New("an own id needs a key and an id")
	}
	conn, err := s.db.Conn(ctx)
	if err != nil {
		return "", err
	}
	defer conn.Close()
	// The setting belongs to one connection, so set it on the one that writes.
	// EXTRA is FULL, and it also syncs the folder after the commit.
	if _, err := conn.ExecContext(ctx, "PRAGMA synchronous=EXTRA"); err != nil {
		return "", err
	}
	tx, err := conn.BeginTx(ctx, nil)
	if err != nil {
		return "", err
	}
	defer func() { _ = tx.Rollback() }()
	now := s.now()
	if _, err := tx.ExecContext(ctx, "DELETE FROM own_ids WHERE created_at < ?", now.Add(-keep).Unix()); err != nil {
		return "", err
	}
	_, err = tx.ExecContext(ctx, "INSERT INTO own_ids VALUES (?, ?, ?) ON CONFLICT (part_key) DO NOTHING",
		key, made, now.Unix())
	if err != nil {
		return "", err
	}
	var id string
	if err := tx.QueryRowContext(ctx, "SELECT id FROM own_ids WHERE part_key = ?", key).Scan(&id); err != nil {
		return "", err
	}
	if err := tx.Commit(); err != nil {
		return "", err
	}
	return id, nil
}

// IsOurs says whether the connector chose this id.
func (s *Store) IsOurs(ctx context.Context, id string) (bool, error) {
	var ours bool
	err := s.db.QueryRowContext(ctx, "SELECT EXISTS (SELECT 1 FROM own_ids WHERE id = ?)", id).Scan(&ours)
	return ours, err
}
