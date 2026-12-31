package main

// These tests send encrypted messages from fake devices to the adapter, offline. They go
// through the library's own decryption, buffer and stores.

import (
	"context"
	"database/sql"
	"encoding/json"
	"maps"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"go.mau.fi/libsignal/ecc"
	"go.mau.fi/libsignal/keys/identity"
	"go.mau.fi/libsignal/keys/prekey"
	"go.mau.fi/libsignal/util/optional"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/appstate"
	waBinary "go.mau.fi/whatsmeow/binary"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/proto/waHistorySync"
	"go.mau.fi/whatsmeow/proto/waMsgApplication"
	"go.mau.fi/whatsmeow/proto/waMsgTransport"
	"go.mau.fi/whatsmeow/proto/waServerSync"
	"go.mau.fi/whatsmeow/proto/waSyncAction"
	"go.mau.fi/whatsmeow/proto/waWeb"
	"go.mau.fi/whatsmeow/store/sqlstore"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	waLog "go.mau.fi/whatsmeow/util/log"
	"google.golang.org/protobuf/proto"
)

var (
	thisDevice = types.JID{User: "15550002222", Device: 1, Server: types.DefaultUserServer}
	thisLID    = types.JID{User: "999000222", Device: 1, Server: types.HiddenUserServer}
	ownPhone   = thisDevice.ToNonAD()
	ownByLID   = thisLID.ToNonAD()
	them       = types.NewJID("15550009999", types.DefaultUserServer)
	themByLID  = types.NewJID("999000999", types.HiddenUserServer)
)

// watch records each write to the tables that can hold content, names, settings or message
// keys: a search at the end alone misses what was there for a moment.
func watch(t *testing.T, db *sql.DB) {
	t.Helper()
	queries := []string{`CREATE TABLE IF NOT EXISTS writes (n INTEGER PRIMARY KEY, what TEXT)`}
	for table, what := range map[string]string{
		"whatsmeow_event_buffer":    `'buffer ' || CASE WHEN NEW.plaintext IS NULL THEN 'emptied' ELSE 'text' END`,
		"whatsmeow_contacts":        `'contact ' || NEW.their_jid`,
		"whatsmeow_chat_settings":   `'settings ' || NEW.chat_jid`,
		"whatsmeow_message_secrets": `'key ' || NEW.chat_jid`,
		"whatsmeow_retry_buffer":    `'retry'`,
	} {
		for _, on := range []string{"INSERT", "UPDATE"} {
			queries = append(queries, "CREATE TRIGGER IF NOT EXISTS w_"+on+table+" AFTER "+on+" ON "+table+
				" BEGIN INSERT INTO writes (what) VALUES ("+what+"); END")
		}
	}
	for _, query := range queries {
		if _, err := db.Exec(query); err != nil {
			t.Fatal(err)
		}
	}
}

func writes(t *testing.T, db *sql.DB) (all []string) {
	t.Helper()
	rows, err := db.Query(`SELECT what FROM writes ORDER BY n`)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	for rows.Next() {
		var what string
		if err := rows.Scan(&what); err != nil {
			t.Fatal(err)
		}
		all = append(all, what)
	}
	return all
}

// adapter opens the real adapter on a folder. A new folder gets a fake link, saved as the
// pairing saves it: the stores of the run must be in place right after that.
func adapter(t *testing.T, dir string, own, ownStore bool, killAt string) *phone {
	t.Helper()
	s, _ := start(t, dir, own)
	s.ownStore, s.killAt = ownStore, killAt
	p, err := openPhone(context.Background(), s, false)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { p.db.Close() })
	s.lib = p
	watch(t, p.db)
	if p.client.Store.ID == nil {
		if err := fakeLink(context.Background(), p.client.Store, thisDevice, thisLID); err != nil {
			t.Fatal(err)
		}
	}
	return p
}

// sender is another fake device, which encrypts with the library's own code.
func sender(t *testing.T, id types.JID) *whatsmeow.Client {
	t.Helper()
	db, err := sql.Open("sqlite", "file:"+filepath.Join(t.TempDir(), "other.db")+"?_pragma=foreign_keys(1)")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Close() })
	box := sqlstore.NewWithDB(db, "sqlite3", nil)
	if err := box.Upgrade(context.Background()); err != nil {
		t.Fatal(err)
	}
	device, err := box.GetFirstDevice(context.Background())
	if err == nil {
		err = fakeLink(context.Background(), device, id, types.EmptyJID)
	}
	if err != nil {
		t.Fatal(err)
	}
	return whatsmeow.NewClient(device, nil)
}

func keys(p *phone) *prekey.Bundle {
	d := p.client.Store
	return prekey.NewBundle(d.RegistrationID, uint32(d.ID.Device), optional.NewEmptyUint32(), d.SignedPreKey.KeyID, nil,
		ecc.NewDjbECPublicKey(*d.SignedPreKey.Pub), *d.SignedPreKey.Signature,
		identity.NewKey(ecc.NewDjbECPublicKey(*d.IdentityKey.Pub)))
}

// stanza is a message from a device, as the server hands it over.
func stanza(id string, from types.JID, enc *waBinary.Node) *waBinary.Node {
	return &waBinary.Node{Tag: "message", Content: []waBinary.Node{*enc},
		Attrs: waBinary.Attrs{"id": id, "from": from, "type": "text", "t": "1700000000"}}
}

// encrypted is a message of protocol 2.
func encrypted(t *testing.T, p *phone, id string, from types.JID, msg *waE2E.Message) *waBinary.Node {
	t.Helper()
	data, err := proto.Marshal(msg)
	if err != nil {
		t.Fatal(err)
	}
	enc, _, err := sender(t, from).DangerousInternals().EncryptMessageForDevice(context.Background(), data, thisDevice, keys(p), nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	return stanza(id, from, enc)
}

// encrypted3 is a device-sent message of protocol 3.
func encrypted3(t *testing.T, p *phone, id string, from types.JID, to string) *waBinary.Node {
	t.Helper()
	application, err := proto.Marshal(&waMsgApplication.MessageApplication{})
	if err != nil {
		t.Fatal(err)
	}
	payload := &waMsgTransport.MessageTransport_Payload{ApplicationPayload: &waCommon.SubProtocol{
		Payload: application, Version: proto.Int32(waMsgTransport.FBMessageApplicationVersion)}}
	dsm := &waMsgTransport.MessageTransport_Protocol_Integral_DeviceSentMessage{DestinationJID: &to}
	enc, err := sender(t, from).DangerousInternals().EncryptMessageForDeviceV3(context.Background(), payload, nil, dsm, thisDevice, keys(p), nil)
	if err != nil {
		t.Fatal(err)
	}
	enc.Attrs["v"] = "3" // as the server sends it: every attribute is text
	return stanza(id, from, enc)
}

func receive(p *phone, n *waBinary.Node) {
	// The library handles a stanza with this context.
	p.client.DangerousInternals().HandleEncryptedMessage(p.client.BackgroundEventCtx, n)
}

func deviceSent(to types.JID, inner *waE2E.Message) *waE2E.Message {
	return &waE2E.Message{DeviceSentMessage: &waE2E.DeviceSentMessage{DestinationJID: new(to.String()), Message: inner}}
}

func text(s string) *waE2E.Message { return &waE2E.Message{Conversation: &s} }

// overtaken writes the line of another delivery after each line of this one, as the library
// can when one message takes more than 5 minutes, or after a reconnect.
type overtaken struct{ waLog.Logger }

func (o overtaken) Debugf(format string, args ...any) {
	o.Logger.Debugf(format, args...)
	done := make(chan struct{})
	go func() { defer close(done); o.Logger.Debugf(format, fakeSelf) }()
	<-done
}

// Guard: the own store and the filter decide the same for each form of a message, and only a
// message of the own account to itself gets a row. Forms that no phone sends are made here.
func TestOwnStoreAndFilterAgree(t *testing.T) {
	p := adapter(t, t.TempDir(), true, true, "")
	group := types.NewJID("123", types.GroupServer)
	setting := &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{Type: waE2E.ProtocolMessage_EPHEMERAL_SETTING.Enum()}}
	inGroup := encrypted(t, p, "group", them, deviceSent(ownPhone, text("x")))
	inGroup.Attrs["from"], inGroup.Attrs["participant"] = group, them
	ownInGroup := encrypted(t, p, "own-group", ownPhone, deviceSent(ownPhone, text("x")))
	ownInGroup.Attrs["from"], ownInGroup.Attrs["participant"] = group, ownPhone
	rejected, transports := 0, []bool{}
	p.client.AddEventHandler(func(evt any) {
		if fb, ok := evt.(*events.FBMessage); ok {
			transports = append(transports, fb.Transport != nil)
		}
	})
	p.client.Log = overtaken{p.client.Log}
	for name, form := range map[string]struct {
		node *waBinary.Node
		want bool
	}{
		"own":                  {encrypted(t, p, "own", ownPhone, deviceSent(ownPhone, text("x"))), true},
		"own, linked id":       {encrypted(t, p, "lid", ownByLID, deviceSent(ownByLID, text("x"))), true},
		"own, to linked id":    {encrypted(t, p, "to-lid", ownPhone, deviceSent(ownByLID, text("x"))), true},
		"own picture":          {encrypted(t, p, "picture", ownPhone, deviceSent(ownPhone, &waE2E.Message{ImageMessage: &waE2E.ImageMessage{}})), true},
		"to another person":    {encrypted(t, p, "to-them", ownPhone, deviceSent(them, text("x"))), false},
		"to a group":           {encrypted(t, p, "to-group", ownPhone, deviceSent(group, text("x"))), false},
		"another person":       {encrypted(t, p, "them", them, deviceSent(ownPhone, text("x"))), false},
		"a linked person":      {encrypted(t, p, "them-lid", themByLID, deviceSent(ownByLID, text("x"))), false},
		"a group":              {inGroup, false},
		"own, but in a group":  {ownInGroup, false}, // a form that no phone sends
		"not device-sent":      {encrypted(t, p, "plain", ownPhone, text("x")), false},
		"protocol message":     {encrypted(t, p, "setting", ownPhone, deviceSent(ownPhone, setting)), false},
		"protocol 3":           {encrypted3(t, p, "three", ownPhone, ownPhone.String()), false}, // no destination reaches the filter
		"protocol 3, a person": {encrypted3(t, p, "three-them", them, ownPhone.String()), false},
	} {
		before := len(writes(t, p.db))
		receive(p, form.node)
		id := form.node.Attrs["id"].(string)
		stored := writes(t, p.db)[before:]
		kept := slices.Equal(stored, []string{"buffer text", "buffer emptied"})
		if kept != form.want || (!form.want && len(stored) != 0) || p.spike.receiver.have[id] != form.want {
			t.Errorf("%s: writes %v, accepted %v, want %v", name, stored, p.spike.receiver.have[id], form.want)
		}
		if !form.want {
			rejected++
			if strings.Contains(results(t, p.spike), `"`+id+`"`) {
				t.Errorf("%s: recorded", name)
			}
		}
	}
	// The reason that protocol 3 is not accepted: both reach the handler without the part that
	// names the destination.
	if !slices.Equal(transports, []bool{false, false}) {
		t.Errorf("protocol 3 events with a transport part: %v", transports)
	}
	got := counts(t, p.spike)
	if got["own_store v2 not_accepted"] != rejected-2 || got["own_store v3 not_accepted"] != 2 || got["own_store v3 no_destination"] != 2 {
		t.Errorf("counts %v, %d rejected", got, rejected)
	}
}

func counts(t *testing.T, s *spike) (n map[string]int) {
	t.Helper()
	if err := json.Unmarshal([]byte(files(t, s.dir)[filepath.Join(s.dir, countFile)]), &n); err != nil {
		t.Fatal(err)
	}
	return n
}

// synced hands the adapter a contact name and a chat setting as the app state does.
func synced(p *phone, chat types.JID) {
	for index, action := range map[string]*waSyncAction.SyncActionValue{
		appstate.IndexContact: {ContactAction: &waSyncAction.ContactAction{FullName: new("MARKER")}},
		appstate.IndexMute:    {MuteAction: &waSyncAction.MuteAction{Muted: new(true)}},
	} {
		p.client.DangerousInternals().DispatchAppState(context.Background(), appstate.WAPatchRegular, appstate.Mutation{
			Operation: waServerSync.SyncdMutation_SET, Index: []string{index, chat.String()}, Action: action}, false)
	}
}

// batch hands the adapter the message keys of three chats at once, as a history sync does.
func batch(p *phone) {
	var all []*waHistorySync.Conversation
	for _, chat := range []types.JID{ownPhone, them, types.NewJID("123", types.GroupServer)} {
		all = append(all, &waHistorySync.Conversation{ID: new(chat.String()), Messages: []*waHistorySync.HistorySyncMsg{{Message: &waWeb.WebMessageInfo{
			Key: &waCommon.MessageKey{FromMe: new(true), ID: new("batch")}, MessageSecret: make([]byte, 32)}}}})
	}
	p.client.DangerousInternals().StoreHistoricalMessageSecrets(context.Background(), all)
}

// Guard: in the mode for an own number no name, setting, key of another chat or text of
// another person is written at any time: link, traffic, restart and unlink.
func TestOwnModeWritesOnlyOwnContent(t *testing.T) {
	// The record sees names and settings where they are stored: a run for a test number.
	control := adapter(t, t.TempDir(), false, false, "")
	synced(control, them)
	if got := writes(t, control.db); len(got) < 2 {
		t.Fatalf("the record misses writes: %v", got)
	}
	// Keys that arrive in a batch: a test number keeps all three, an own number one.
	for own, want := range map[bool]int{false: 3, true: 1} {
		p := adapter(t, t.TempDir(), own, false, "")
		batch(p)
		if got := writes(t, p.db); len(got) != want || !slices.Contains(got, "key "+fakeSelf) {
			t.Errorf("a batch of keys, own %v: writes %v", own, got)
		}
	}
	withKey := func(m *waE2E.Message) *waE2E.Message {
		m.MessageContextInfo = &waE2E.MessageContextInfo{MessageSecret: make([]byte, 32)}
		return m
	}
	for _, ownStore := range []bool{false, true} {
		dir := t.TempDir()
		traffic := func(p *phone, id string) {
			synced(p, them)
			synced(p, ownPhone)
			receive(p, encrypted(t, p, "them"+id, them, withKey(deviceSent(ownPhone, text("MARKER")))))
			receive(p, encrypted(t, p, "own"+id, ownPhone, withKey(deviceSent(ownPhone, text("mine")))))
		}
		p := adapter(t, dir, true, ownStore, "")
		traffic(p, "1")
		if err := p.client.Store.Save(context.Background()); err != nil { // as for a new push name
			t.Fatal(err)
		}
		traffic(p, "2")
		p.db.Close()
		p = adapter(t, dir, true, ownStore, "")
		traffic(p, "3")
		var seen []string
		p.logout = func(ctx context.Context) error {
			err := p.client.Store.Delete(ctx)
			seen = writes(t, p.db)
			return err
		}
		if err := p.Unlink(context.Background()); err != nil {
			t.Fatal(err)
		}
		one := []string{"key " + fakeSelf}
		if ownStore {
			one = []string{"buffer text", "key " + fakeSelf, "buffer emptied"}
		}
		if want := slices.Concat(one, one, one); !slices.Equal(seen, want) {
			t.Errorf("own store %v: writes %v, want %v", ownStore, seen, want)
		}
	}
}

// With the buffer off nothing sees the destination of protocol 3: the reason it is count only.
// A message that cannot be read is count only too.
func TestOwnModeOnlyCountsWhatHasNoProof(t *testing.T) {
	p := adapter(t, t.TempDir(), true, false, "")
	broken := encrypted(t, p, "BROKEN", them, text("x"))
	broken.GetChildren()[0].Content.([]byte)[20] ^= 1
	receive(p, broken)
	receive(p, encrypted3(t, p, "THREE", ownPhone, ownPhone.String()))
	if got := results(t, p.spike); strings.Contains(got, "BROKEN") || strings.Contains(got, "THREE") ||
		strings.Contains(got, "undecryptable") || strings.Contains(got, "FBMessage") {
		t.Errorf("recorded:\n%s", got)
	}
	want := map[string]int{"off unread not_accepted": 1, "off v3 not_accepted": 1, "off v3 no_destination": 1}
	if got := counts(t, p.spike); !maps.Equal(got, want) || len(writes(t, p.db)) != 0 {
		t.Errorf("counts %v, writes %v", got, writes(t, p.db))
	}
}
