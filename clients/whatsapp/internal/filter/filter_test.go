package filter

import (
	"context"
	"errors"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"synth.local/whatsapp/internal/ownids"
	"synth.local/whatsapp/internal/store"
)

// Made-up accounts. Each person has a phone form and an internal form.
const (
	me, meLID       = "15550000001@s.whatsapp.net", "900000001@lid"
	owner, ownerLID = "15550000002@s.whatsapp.net", "900000002@lid"
	other           = "15550000003@s.whatsapp.net"
)

type fakeIDs struct {
	ours string
	err  error
}

func (f fakeIDs) IsOurs(_ context.Context, id string) (bool, error) { return id == f.ours, f.err }

// filter has one linked chat: the owner's, or our own in own-number mode.
func filter(ownNumber bool) *Filter {
	linked := owner
	if ownNumber {
		linked = me
	}
	return &Filter{OwnNumber: ownNumber, Own: []string{me, meLID}, IDs: fakeIDs{ours: "OURS"},
		Linked: func(chat string) bool { return chat == linked }}
}

func text(chat, body string, fromMe bool) Incoming {
	return Incoming{ID: "M1", Chat: chat, FromMe: fromMe, Sent: time.Unix(1_800_000_000, 0).UTC(),
		Content: func() Content { return Content{Kind: "text", Text: body} }}
}

// unread is a message whose content the filter must not look at.
func unread(t *testing.T, chat string, fromMe bool) Incoming {
	m := text(chat, "", fromMe)
	m.Content = func() Content {
		t.Errorf("the content of a message in %q (from me: %v) was read", chat, fromMe)
		return Content{}
	}
	return m
}

func dropped(t *testing.T, f *Filter, m Incoming, reason string) {
	t.Helper()
	got := f.Decide(m)
	if (got.Err != nil) != (reason == "lookup_failed") {
		t.Errorf("chat %q: error %v with the reason %q", m.Chat, got.Err, reason)
	}
	got.Err = nil
	if got != (Decision{Reason: reason}) {
		t.Errorf("chat %q: decision %+v, want only the reason %q", m.Chat, got, reason)
	}
}

func forwarded(t *testing.T, f *Filter, m Incoming) Decision {
	t.Helper()
	got := f.Decide(m)
	if !got.Forward || got.Reason != "" {
		t.Fatalf("chat %q: decision %+v, want forward", m.Chat, got)
	}
	return got
}

// restarted reserves an id for the key, and gives the store that a new start of
// the program opens. Nothing is closed, as after a kill.
func restarted(t *testing.T, key string) (*ownids.Store, string) {
	t.Helper()
	path, made := filepath.Join(t.TempDir(), "connector.db"), 0
	open := func() *ownids.Store {
		db, err := store.Open(path)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = db.Close() })
		s, err := ownids.New(context.Background(), db, func() string { made++; return strings.Repeat("A", made) })
		if err != nil {
			t.Fatal(err)
		}
		return s
	}
	id, err := open().Reserve(context.Background(), key)
	if err != nil {
		t.Fatal(err)
	}
	return open(), id
}

func echo(t *testing.T, ids *ownids.Store, id string) {
	t.Helper()
	f := filter(true)
	f.IDs = ids
	m := text(me, "a reply", true)
	m.ID = id
	dropped(t, f, m, "own_id")
}

func TestOwnReplyIsDropped(t *testing.T) {
	m := text(me, "a reply", true)
	m.ID = "OURS"
	dropped(t, filter(true), m, "own_id")
}

func TestOwnReplyIsDroppedAfterCrashBeforeSend(t *testing.T) {
	ids, id := restarted(t, "7")
	// The part is leased again and goes out with the same id.
	if again, err := ids.Reserve(context.Background(), "7"); err != nil || again != id {
		t.Fatalf("second Reserve = %q, %v; want %q", again, err, id)
	}
	echo(t, ids, id)
}

func TestOwnReplyIsDroppedAfterCrashAfterSend(t *testing.T) {
	ids, id := restarted(t, "7")
	echo(t, ids, id) // the echo comes before the lease does
}

func TestNoticeIsDropped(t *testing.T) {
	ids, id := restarted(t, "notice:factory_down:1")
	echo(t, ids, id)
}

func TestStoreErrorDrops(t *testing.T) {
	f := filter(true)
	f.IDs = fakeIDs{err: errors.New("the disk is gone")}
	dropped(t, f, unread(t, me, true), "lookup_failed")
	// The lookup of the changed message fails too.
	f.IDs = failsFor("TARGET")
	m := text(me, "", true)
	m.Content = func() Content { return Content{Kind: "other", Change: "deleted", Target: "TARGET"} }
	dropped(t, f, m, "lookup_failed")
}

type failsFor string

func (f failsFor) IsOurs(_ context.Context, id string) (bool, error) {
	if id == string(f) {
		return false, errors.New("the disk is gone")
	}
	return false, nil
}

func TestOtherPersonalChatIsDropped(t *testing.T) {
	own, separate := filter(true), filter(false)
	dropped(t, own, unread(t, other, true), "other_chat")  // the owner writes to a friend
	dropped(t, own, unread(t, other, false), "other_chat") // a friend writes
	dropped(t, own, unread(t, me, false), "other_chat")    // not from us
	dropped(t, separate, unread(t, owner, true), "from_me")
	dropped(t, separate, text(other, "hello", false), "unlinked")
}

func TestGroupIsDropped(t *testing.T) {
	for _, chat := range []string{"120000000001@g.us", "15550000009@broadcast", "status@broadcast",
		"120000000002@newsletter", "867051314767696@bot", "@s.whatsapp.net", "nonsense"} {
		for _, own := range []bool{true, false} {
			f := filter(own)
			f.Own, f.Linked = append(f.Own, chat), func(string) bool { return true }
			dropped(t, f, unread(t, chat, own), "not_one_to_one")
		}
	}
}

func TestReplayedHistoryIsDropped(t *testing.T) {
	m := unread(t, owner, false)
	m.Replayed = true
	dropped(t, filter(false), m, "history")
}

func TestOldLiveMessageIsForwarded(t *testing.T) {
	m := text(owner, "from last week", false)
	m.Sent = time.Now().Add(-7 * 24 * time.Hour)
	got := forwarded(t, filter(false), m).Event
	if got.ChatKey != owner || got.SenderKey != owner || got.SenderAltKey != nil || got.ExternalMessageID != "M1" ||
		!got.SentAt.Equal(m.Sent) || got.ContentKind != "text" || got.EntryMethod != "typed" ||
		got.Text == nil || *got.Text != "from last week" || got.Forwarded || got.Edited {
		t.Errorf("event %+v", got)
	}
}

func TestBothIdFormsMatch(t *testing.T) {
	// The message names the internal form. The link holds the phone form.
	for _, c := range []struct {
		own                                 bool
		chat, alt, wantKey, wantAlternative string
	}{
		{false, ownerLID, owner, owner, ownerLID},
		{true, meLID, me, me, meLID},
		{true, meLID, "", me, meLID}, // the library gives no other form
	} {
		m := text(c.chat, "hello", c.own)
		m.Alt = c.alt
		got := forwarded(t, filter(c.own), m).Event
		if got.ChatKey != c.wantKey || got.SenderKey != c.wantKey || got.SenderAltKey == nil ||
			*got.SenderAltKey != c.wantAlternative {
			t.Errorf("chat %q, sender %q, alternative %v; want %q and %q", got.ChatKey, got.SenderKey,
				got.SenderAltKey, c.wantKey, c.wantAlternative)
		}
	}
}

func TestUnlinkedSenderIsNotLogged(t *testing.T) {
	// The filter has no logger, and a drop carries nothing of the message.
	f := filter(false)
	for _, body := range []string{"hello", "link-ABCD234", "link-ABCD23456", " link-ABCD2345", "link-ABCD2345\n",
		"link-ABCDO123", "lin\u212a-ABCD2345", "link-ABCD234\u017f", "my code is link-ABCD2345"} {
		dropped(t, f, text(other, body, false), "unlinked")
	}
	// A code counts only as a typed text message.
	for _, c := range []Content{{Kind: "image", Text: "link-ABCD2345"},
		{Kind: "text", Text: "link-ABCD2345", Forwarded: true},
		{Kind: "text", Text: "link-ABCD2345", Change: "edited", Target: "FIRST"}} {
		m := text(other, "", false)
		m.Content = func() Content { return c }
		dropped(t, f, m, "unlinked")
	}
	for _, body := range []string{"link-ABCD2345", "LINK-wxyz6789"} {
		if got := forwarded(t, f, text(other, body, false)).Event; got.ChatKey != other || *got.Text != body {
			t.Errorf("event %+v", got)
		}
	}
}

// says is a message of the owner with this content.
func says(c Content) Incoming {
	m := text(owner, "", false)
	m.Content = func() Content { return c }
	return m
}

func TestContentKinds(t *testing.T) {
	for _, c := range []struct{ kind, entry, body string }{
		{"text", "typed", "hi"}, {"image", "unknown", ""}, {"voice", "voice", ""},
		{"reaction", "unknown", ""}, {"other", "unknown", ""},
	} {
		// Only the text of a text message goes on.
		got := forwarded(t, filter(false), says(Content{Kind: c.kind, Text: "hi", Forwarded: true})).Event
		body := ""
		if got.Text != nil {
			body = *got.Text
		}
		if got.ContentKind != c.kind || got.EntryMethod != c.entry || body != c.body || !got.Forwarded {
			t.Errorf("%s: event %+v", c.kind, got)
		}
	}
	dropped(t, filter(false), says(Content{}), "no_content")
}

func TestChangesCarryTheOriginalID(t *testing.T) {
	for _, change := range []string{"edited", "deleted"} {
		got := forwarded(t, filter(false), says(Content{Kind: "text", Change: change, Target: "FIRST"}))
		if got.Change != change || got.Event.ExternalMessageID != "FIRST" || got.Event.Edited != (change == "edited") {
			t.Errorf("want %s of FIRST: %+v", change, got)
		}
	}
	// A change of our own reply is not the owner's message.
	dropped(t, filter(false), says(Content{Kind: "other", Change: "deleted", Target: "OURS"}), "own_id")
}

func FuzzOwnNumberForwardsOnlyTheOwnChat(f *testing.F) {
	for _, chat := range []string{me, meLID, other, "status@broadcast", "1@g.us", me + "x", ""} {
		f.Add(chat, me, "link-ABCD2345", true)
		f.Add(chat, "", "hello", false)
	}
	f.Fuzz(func(t *testing.T, chat, alt, body string, fromMe bool) {
		m := text(chat, body, fromMe)
		m.Alt = alt
		filter := filter(true)
		filter.Linked = func(string) bool { return true }
		if filter.Decide(m).Forward && (!fromMe || !slices.Contains(filter.Own, chat) || alt == other) {
			t.Errorf("forwarded: chat %q, alternative %q, from me %v", chat, alt, fromMe)
		}
	})
}
