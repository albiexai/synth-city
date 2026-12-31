package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

var selfID = types.JID{User: "15550002222", Device: 7, Server: types.DefaultUserServer}

// offline opens the real adapter with every call to WhatsApp replaced.
func offline(t *testing.T, eventBuffer bool) *phone {
	t.Helper()
	s, _ := start(t, t.TempDir(), false)
	p, err := openPhone(context.Background(), s, eventBuffer)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { p.db.Close() })
	p.wait, p.show = 50*time.Millisecond, &bytes.Buffer{}
	p.dial = func() error { p.handle(&events.Connected{}); return nil }
	p.codes, p.deliver, p.logout = nil, nil, nil
	return p
}

func TestPhoneOptions(t *testing.T) {
	for _, buffer := range []bool{false, true} {
		c := offline(t, buffer).client
		if !c.SynchronousAck || !c.ManualHistorySyncDownload || c.EnableDecryptedEventBuffer != buffer {
			t.Errorf("buffer %v: sync ack %v, manual history %v, buffer %v", buffer,
				c.SynchronousAck, c.ManualHistorySyncDownload, c.EnableDecryptedEventBuffer)
		}
	}
}

func TestAFailedRecordHoldsTheReceipt(t *testing.T) {
	p := offline(t, false)
	p.spike.file.Close()
	// The library's own dispatch: true means that it sends no receipt.
	held := p.client.DangerousInternals().DispatchEvent(&events.Message{
		Info:    types.MessageInfo{ID: "A", MessageSource: types.MessageSource{Chat: types.NewJID("15550001111", types.DefaultUserServer)}},
		Message: &waE2E.Message{Conversation: new("spike-1")},
	})
	if !held {
		t.Error("the receipt was not held")
	}
}

func TestPhoneConnectWaitsForTheConnectedEvent(t *testing.T) {
	codes := func(items ...whatsmeow.QRChannelItem) func(context.Context) (<-chan whatsmeow.QRChannelItem, error) {
		return func(context.Context) (<-chan whatsmeow.QRChannelItem, error) {
			out := make(chan whatsmeow.QRChannelItem, len(items))
			for _, item := range items {
				out <- item
			}
			close(out)
			return out, nil
		}
	}
	code := whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "fake-qr-code"}

	p := offline(t, false) // a new link: the code goes to the terminal only
	p.codes = codes(code, whatsmeow.QRChannelSuccess)
	if err := p.Connect(context.Background()); err != nil {
		t.Fatal(err)
	}
	if !p.linking.Load() {
		t.Error("a new link: its restart would have a wait")
	}
	p.handle(&events.Connected{}) // a reconnect sends it again
	if p.show.(*bytes.Buffer).Len() == 0 || strings.Contains(results(t, p.spike), "fake-qr") {
		t.Error("the QR code was not shown, or it was recorded")
	}

	p = offline(t, false)
	p.codes = codes(code, whatsmeow.QRChannelTimeout)
	if err := p.Connect(context.Background()); err == nil || !strings.Contains(err.Error(), "link failed") {
		t.Errorf("an expired code: %v", err)
	}

	p = offline(t, false) // linked, but WhatsApp never says that it is connected
	p.client.Store.ID, p.dial = &selfID, func() error { return nil }
	if err := p.Connect(context.Background()); err == nil {
		t.Error("connected without the event")
	}
}

func TestPhoneSendsAndNamesItsOwnChat(t *testing.T) {
	p := offline(t, false)
	p.client.Store.ID = &selfID
	p.client.Store.LID = types.JID{User: "999", Device: 7, Server: types.HiddenUserServer}
	if got := p.Own(); !slices.Equal(got, []string{fakeSelf, "999@lid"}) {
		t.Errorf("own chat = %v, want both forms without the device", got)
	}
	when := time.Unix(1700000000, 0)
	var sent string
	p.deliver = func(_ context.Context, to types.JID, m *waE2E.Message, extra ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error) {
		sent = strings.Join([]string{to.String(), m.GetConversation(), extra[0].ID}, " ")
		return whatsmeow.SendResponse{Timestamp: when}, nil
	}
	at, err := p.Send(context.Background(), fakeOwner, "ID1", "spike-3")
	if err != nil || !at.Equal(when) || sent != fakeOwner+" spike-3 ID1" {
		t.Errorf("sent %q at %v, %v", sent, at, err)
	}
	p.spike.ours["mine"] = 1
	p.handle(&events.Receipt{MessageIDs: []string{"mine", "theirs"}})
	if got := results(t, p.spike); !strings.Contains(got, `"mine"`) || strings.Contains(got, "theirs") {
		t.Errorf("receipts:\n%s", got)
	}
}

func TestUnlinkKeepsTheSessionWhenLogoutFails(t *testing.T) {
	p := offline(t, false)
	if p.Linked() {
		t.Error("a session without a device counts as linked")
	}
	p.client.Store.ID = &selfID
	p.logout = func(context.Context) error { return errors.New("offline") }
	session := filepath.Join(p.spike.dir, sessionFile)
	if err := p.Unlink(context.Background()); err == nil || !p.Linked() {
		t.Errorf("a failed logout: %v", err)
	}
	if _, err := os.Stat(session); err != nil {
		t.Fatal("the session is gone after a failed logout")
	}
	p.logout = func(context.Context) error { return nil }
	if err := p.Unlink(context.Background()); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(session); !os.IsNotExist(err) {
		t.Error("the session is still there")
	}
}

func TestOnlyARemovalOnThePhoneForgetsTheChat(t *testing.T) {
	p := offline(t, false)
	peer := filepath.Join(p.spike.dir, peerFile)
	for _, name := range []string{peer, peer + ".tmp"} {
		if err := os.WriteFile(name, []byte(other), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	files := func() (n int) {
		for _, name := range []string{peer, peer + ".tmp"} {
			if _, err := os.Stat(name); err == nil {
				n++
			}
		}
		return n
	}
	p.handle(&events.Disconnected{}) // a lost connection keeps the chat
	if files() != 2 {
		t.Errorf("%d chat files after a lost connection", files())
	}
	p.handle(&events.LoggedOut{Reason: events.ConnectFailureLoggedOut})
	if files() != 0 || !strings.Contains(results(t, p.spike), `"LoggedOut"`) {
		t.Errorf("%d chat files after the phone removed the link", files())
	}
}

func TestConvert(t *testing.T) {
	protocol := func(kind waE2E.ProtocolMessage_Type) *waE2E.Message {
		return &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{Type: kind.Enum()}}
	}
	yes := true
	for want, msg := range map[string]*waE2E.Message{
		"history":  protocol(waE2E.ProtocolMessage_HISTORY_SYNC_NOTIFICATION),
		"protocol": protocol(waE2E.ProtocolMessage_APP_STATE_SYNC_KEY_SHARE),
		"revoke":   protocol(waE2E.ProtocolMessage_REVOKE),
		"edit":     protocol(waE2E.ProtocolMessage_MESSAGE_EDIT),
		"voice":    {AudioMessage: &waE2E.AudioMessage{PTT: &yes}},
		"audio":    {AudioMessage: &waE2E.AudioMessage{}},
		"image":    {ImageMessage: &waE2E.ImageMessage{}},
		"reaction": {ReactionMessage: &waE2E.ReactionMessage{}},
		"other":    {},
		"text":     {ExtendedTextMessage: &waE2E.ExtendedTextMessage{Text: new("spike-4"), ContextInfo: &waE2E.ContextInfo{IsForwarded: &yes}}},
	} {
		got := convert(&events.Message{Message: msg})
		if got.Kind != want || got.Forwarded != (want == "text") || (got.Text == "spike-4") != (want == "text") {
			t.Errorf("%s: got %q, forwarded %v, text %q", want, got.Kind, got.Forwarded, got.Text)
		}
	}
	// A message of ours to someone else has our own id as the sender's other form.
	got := convert(&events.Message{Info: types.MessageInfo{MessageSource: types.MessageSource{
		Chat: selfID, IsFromMe: true, SenderAlt: types.NewJID("1", "lid"), RecipientAlt: types.NewJID("2", "lid")}}})
	if got.Chat != fakeSelf || got.Alt != "2@lid" || !got.FromMe {
		t.Errorf("own: chat %q, other form %q, from me %v", got.Chat, got.Alt, got.FromMe)
	}
	when := time.Unix(1700000000, 0)
	got = convert(&events.Message{Info: types.MessageInfo{ID: "A", Timestamp: when, MessageSource: types.MessageSource{
		Chat: selfID, IsGroup: true, SenderAlt: types.NewJID("1", "lid"), RecipientAlt: types.NewJID("2", "lid")}}})
	if got.ID != "A" || !got.Sent.Equal(when) || !got.Group || got.FromMe || got.Alt != "1@lid" {
		t.Errorf("theirs: %+v", got)
	}
	// The first message usually has its text in this plain form.
	if got = convert(&events.Message{Message: &waE2E.Message{Conversation: new("spike-1")}}); got.Kind != "text" || got.Text != "spike-1" {
		t.Errorf("plain text: %q %q", got.Kind, got.Text)
	}
	if got = convert(&events.Message{Info: types.MessageInfo{MessageSource: types.MessageSource{SenderAlt: selfID}}}); got.Alt != fakeSelf {
		t.Errorf("other form with a device: %q", got.Alt)
	}
	image := &waE2E.ImageMessage{ContextInfo: &waE2E.ContextInfo{IsForwarded: &yes}}
	if got = convert(&events.Message{Message: &waE2E.Message{ImageMessage: image}}); !got.Forwarded {
		t.Error("a forwarded image was not marked")
	}
	if got = convert(&events.Message{}); got.Alt != "" {
		t.Errorf("no other form: %q", got.Alt)
	}
	if got = convert(&events.Message{IsEdit: true}); got.Kind != "edit" {
		t.Errorf("an edit: %q", got.Kind)
	}
}

func TestPhoneSendsAFile(t *testing.T) {
	p := offline(t, false)
	var uploaded whatsmeow.MediaType
	var sent *waE2E.Message
	p.upload = func(_ context.Context, data []byte, kind whatsmeow.MediaType) (whatsmeow.UploadResponse, error) {
		uploaded = kind
		return whatsmeow.UploadResponse{URL: "u", DirectPath: "/d", MediaKey: []byte("k"), FileEncSHA256: []byte("e"),
			FileSHA256: []byte("s"), FileLength: uint64(len(data))}, nil
	}
	p.deliver = func(_ context.Context, _ types.JID, m *waE2E.Message, extra ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error) {
		sent = m
		if extra[0].ID != "ID1" {
			t.Errorf("id %q", extra[0].ID)
		}
		return whatsmeow.SendResponse{}, nil
	}
	for _, kind := range fileKinds {
		file := trialFile(kind)
		if _, err := p.Send(context.Background(), fakeOwner, "ID1", "x"); err != nil {
			t.Fatal(err)
		}
		if _, err := p.SendFile(context.Background(), fakeOwner, "ID1", file); err != nil {
			t.Fatal(err)
		}
		media, ok := downloadable(sent)
		if !ok || media.GetDirectPath() != "/d" || string(media.GetMediaKey()) != "k" ||
			string(media.GetFileEncSHA256()) != "e" || string(media.GetFileSHA256()) != "s" {
			t.Fatalf("%s: the message does not point to the upload: %v", kind, sent)
		}
		got, _, _, _ := shapeOf(&events.Message{Message: sent})
		picture := kind == "jpg"
		if got.Type != file.Type || got.Size != uint64(len(file.Data)) || (got.Media == "picture") != picture ||
			(uploaded == whatsmeow.MediaImage) != picture || (sent.GetDocumentMessage().GetFileName() == file.Name) == picture {
			t.Errorf("%s: sent %+v as %q", kind, got, uploaded)
		}
	}
	sent = nil
	p.upload = func(context.Context, []byte, whatsmeow.MediaType) (whatsmeow.UploadResponse, error) {
		return whatsmeow.UploadResponse{}, errors.New("offline")
	}
	if _, err := p.SendFile(context.Background(), fakeOwner, "ID1", trialFile("txt")); err == nil || sent != nil {
		t.Errorf("sent without its upload: %v %v", sent, err)
	}
}

func TestPhoneDownloadsAReceivedFile(t *testing.T) {
	p := offline(t, false)
	p.spike.own, p.client.Store.ID = true, &selfID
	var fetched []whatsmeow.DownloadableMessage
	p.fetch = func(_ context.Context, file whatsmeow.DownloadableMessage, _ whatsmeow.File) error {
		fetched = append(fetched, file)
		return nil
	}
	image := &waE2E.ImageMessage{DirectPath: new("/d")}
	notMine := types.NewJID("15550009999", types.DefaultUserServer)
	for id, c := range map[string]struct {
		chat types.JID
		msg  *waE2E.Message
	}{
		"text":  {selfID, &waE2E.Message{Conversation: new("hello")}},
		"other": {notMine, &waE2E.Message{ImageMessage: image}},
		"file": {selfID, &waE2E.Message{AssociatedChildMessage: &waE2E.FutureProofMessage{
			Message: &waE2E.Message{ImageMessage: image}}}},
	} {
		p.handle(&events.Message{Info: types.MessageInfo{ID: id,
			MessageSource:  types.MessageSource{Chat: c.chat, Sender: selfID, IsFromMe: true},
			DeviceSentMeta: &types.DeviceSentMeta{DestinationJID: c.chat.String()}}, Message: c.msg})
	}
	p.spike.downloads.Wait()
	if len(fetched) != 1 || fetched[0].GetDirectPath() != "/d" {
		t.Errorf("fetched %v, want only the file of the chosen chat", fetched)
	}
}

// Guard: the library's upload error holds the address with the media login. Nothing keeps it.
func TestFailedUploadKeepsNoAddressOrLogin(t *testing.T) {
	const address = "https://media.invalid/mms/document/x?auth=FAKE-LOGIN&token=t"
	failure := &url.Error{Op: "Post", URL: address, Err: context.Canceled}
	p := offline(t, false)
	p.spike.lib = p
	p.upload = func(context.Context, []byte, whatsmeow.MediaType) (whatsmeow.UploadResponse, error) {
		return whatsmeow.UploadResponse{}, fmt.Errorf("failed to execute request: %w", failure)
	}
	if _, err := p.SendFile(context.Background(), fakeOwner, "ID1", trialFile("txt")); err == nil || err.Error() != "upload failed" {
		t.Errorf("error %v", err)
	}
	var printed bytes.Buffer
	log.SetOutput(&printed)
	defer log.SetOutput(os.Stderr)
	p.spike.send(context.Background(), fakeOwner, "ID1", 1, "txt")
	kept := printed.String()
	files, err := os.ReadDir(p.spike.dir)
	if err != nil {
		t.Fatal(err)
	}
	for _, file := range files {
		data, err := os.ReadFile(filepath.Join(p.spike.dir, file.Name()))
		if err != nil {
			t.Fatal(err)
		}
		kept += string(data)
	}
	if !strings.Contains(kept, "send failed: upload failed") || strings.Contains(kept, "FAKE-LOGIN") || strings.Contains(kept, "media.invalid") {
		t.Errorf("log and state folder:\n%s", kept)
	}
	// The second guard: an address leaves no error text that another path prints.
	if got := scrub(failure.Error()); strings.Contains(got, "FAKE-LOGIN") || strings.Contains(got, "media.invalid") {
		t.Errorf("scrubbed: %q", got)
	}
}
