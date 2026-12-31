package main

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestReceiverRefusesARepeat(t *testing.T) {
	path := filepath.Join(t.TempDir(), receiverFile)
	take := func(r *receiver, id string, want bool) {
		t.Helper()
		if repeat, err := r.take(id, "text"); err != nil || repeat != want {
			t.Errorf("%s: repeat %v, %v", id, repeat, err)
		}
	}
	open := func() *receiver {
		t.Helper()
		r, err := openReceiver(path)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { r.file.Close() })
		return r
	}
	r := open()
	take(r, "A", false)
	take(r, "A", true)
	if _, err := r.file.WriteString(`{"id":"C`); err != nil { // a kill cut this line
		t.Fatal(err)
	}
	r = open()
	take(r, "A", true)
	take(r, "B", false)
	take(open(), "B", true)
	r = open()
	r.file.Close()
	if _, err := r.take("D", "text"); err == nil || r.have["D"] {
		t.Error("a message that was not stored counts as stored")
	}
}

func TestLostAnswerHoldsTheReceipt(t *testing.T) {
	s, _ := start(t, t.TempDir(), true)
	s.receiver.lose = 1
	fetched := 0
	m := incoming{ID: "A", Chat: fakeSelf, Sender: fakeSelf, SentTo: fakeSelf, Kind: "other", FromMe: true,
		fetch: func(context.Context, *os.File) error { fetched++; return nil }}
	if s.message(m) || !s.message(m) {
		t.Error("the receipt must wait for the second delivery")
	}
	s.downloads.Wait()
	got := results(t, s)
	if fetched != 1 || !strings.Contains(got, `"receiver":"answer_lost"`) || !strings.Contains(got, `"receiver":"refused_repeat"`) {
		t.Errorf("fetched %d times:\n%s", fetched, got)
	}
	s.receiver.file.Close()
	if s.message(incoming{ID: "B", Chat: fakeSelf, Sender: fakeSelf, SentTo: fakeSelf, Kind: "text", FromMe: true}) {
		t.Error("a receipt for a message that the receiver did not store")
	}
}
