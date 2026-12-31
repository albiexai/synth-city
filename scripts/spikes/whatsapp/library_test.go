package main

import (
	"context"
	"errors"
	"path/filepath"
	"strings"
	"testing"

	"github.com/rs/zerolog"
	signallog "go.mau.fi/libsignal/logger"
	"go.mau.fi/libsignal/protocol"
	"go.mau.fi/whatsmeow"
	waBinary "go.mau.fi/whatsmeow/binary"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// The warnings come from the library itself: a message that it cannot decrypt.
func TestLibraryLinesAreCountedByFormatOnly(t *testing.T) {
	p := adapter(t, t.TempDir(), true, false, "")
	for id, from := range map[string]types.JID{"THEIRS": them, "MINE": ownPhone} {
		broken := encrypted(t, p, id, from, text("MARKER"))
		broken.GetChildren()[0].Content.([]byte)[20] ^= 1
		receive(p, broken)
	}
	done := make(chan struct{}) // a line outside the handling of a message
	go func() {
		defer close(done)
		p.client.Log.Sub("Socket").Errorf("lost %s", "MARKER")
		p.client.Log.Sub("Socket").Errorf("lost %s", them)
	}()
	<-done
	got := files(t, p.spike.dir)[filepath.Join(p.spike.dir, libraryFile)]
	const failed = `warning: Error decrypting message %s from %s: %v`
	for _, want := range []string{`"` + failed + `":1`, `"another chat, ` + failed + `":1`, `"error: lost %s":2`} {
		if !strings.Contains(got, want) {
			t.Errorf("no %s in %s", want, got)
		}
	}
	if strings.Contains(got, "MARKER") || strings.Contains(got, them.User) || strings.Contains(got, "THEIRS") {
		t.Errorf("an argument is in the counts: %s", got)
	}
}

// Point 10 and point 6: the other side asks for a file again, and a disconnect cuts a send.
func TestRepeatsOfTheLibraryAreRecorded(t *testing.T) {
	ctx := context.Background()
	p := adapter(t, t.TempDir(), false, false, "")
	p.spike.ours["mine"], p.spike.files["mine"] = 1, "pdf"
	ask := func(id string) {
		receipt := &events.Receipt{MessageSource: types.MessageSource{Chat: them, Sender: them},
			MessageIDs: []types.MessageID{id}, Type: types.ReceiptTypeRetry}
		p.handle(receipt)
		_ = p.client.DangerousInternals().HandleRetryReceipt(ctx, receipt, &waBinary.Node{Tag: "receipt", Content: []waBinary.Node{
			{Tag: "retry", Attrs: waBinary.Attrs{"id": id, "t": "1700000000", "count": "1"}}}})
	}
	ask("mine") // as after a restart: the library has no copy
	if got := results(t, p.spike); strings.Count(got, `"detail":"retry","file":"pdf"`) != 1 || strings.Contains(got, "repeat_started") {
		t.Errorf("without a copy:\n%s", got)
	}
	for _, id := range []string{"mine", "theirs"} {
		if err := p.client.DangerousInternals().AddRecentMessage(ctx, them, id, &waE2E.Message{Conversation: new("x")}, nil); err != nil {
			t.Fatal(err)
		}
		ask(id)
	}
	if got := results(t, p.spike); strings.Count(got, `"repeat_started","id":"mine","detail":"retry_request"`) != 1 || strings.Contains(got, "theirs") {
		t.Errorf("with a copy:\n%s", got)
	}

	p.client.Disconnect() // so that the library does not wait for a new connection
	for _, cut := range []struct{ kind, id string }{{"message send", "mine"}, {"message send", "theirs"}, {"info query", "mine"}} {
		_, _ = p.client.DangerousInternals().RetryFrame(ctx, cut.kind, cut.id, nil, &waBinary.Node{Tag: "xmlstreamend"}, 0)
	}
	got := results(t, p.spike)
	for _, event := range []string{"send_interrupted", "library_gave_up"} {
		if strings.Count(got, `"`+event+`","id":"mine"`) != 1 || strings.Count(got, `"`+event+`"`) != 1 {
			t.Errorf("%s:\n%s", event, got)
		}
	}
}

// The clear of the buffer fails: the text stays in the session file, and only the second
// logger of the library says so.
func TestTheSecondLoggerIsCountedByMessageOnly(t *testing.T) {
	p := adapter(t, t.TempDir(), true, true, "")
	if _, err := p.db.Exec(`CREATE TRIGGER kept BEFORE UPDATE ON whatsmeow_event_buffer
		BEGIN SELECT RAISE(ABORT, 'MARKER'); END`); err != nil {
		t.Fatal(err)
	}
	receive(p, encrypted(t, p, "MINE", ownPhone, deviceSent(ownPhone, text("spike-1"))))
	got := files(t, p.spike.dir)[filepath.Join(p.spike.dir, libraryFile)]
	if !strings.Contains(got, `"error: Failed to clear buffered event plaintext":1`) {
		t.Errorf("not counted: %s", got)
	}
	if strings.Contains(got, "MARKER") || strings.Contains(got, "MINE") || strings.Contains(got, ownPhone.User) {
		t.Errorf("an argument or a field is in the counts: %s", got)
	}
}

// Calls with a context of the program reach the same logger.
func TestSendsAndTheLogoutAreCounted(t *testing.T) {
	p := offline(t, false)
	line := func(ctx context.Context) { zerolog.Ctx(ctx).Warn().Str("id", "MARKER").Msg("fixed") }
	p.deliver = func(ctx context.Context, _ types.JID, _ *waE2E.Message, _ ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error) {
		line(ctx)
		return whatsmeow.SendResponse{}, nil
	}
	p.upload = func(ctx context.Context, _ []byte, _ whatsmeow.MediaType) (whatsmeow.UploadResponse, error) {
		line(ctx)
		return whatsmeow.UploadResponse{}, nil
	}
	p.logout = func(ctx context.Context) error { line(ctx); return errors.New("kept") }
	ctx := context.Background()
	_, _ = p.Send(ctx, fakeOwner, "ID1", "x")
	_, _ = p.SendFile(ctx, fakeOwner, "ID2", trialFile(fileKinds[0]))
	_ = p.Unlink(ctx)
	got := files(t, p.spike.dir)[filepath.Join(p.spike.dir, libraryFile)]
	if got != `{"warning: fixed":4}` {
		t.Errorf("counts: %s", got)
	}
}

// The Signal library puts the arguments into its message, so only its source place is kept.
func TestSignalLinesAreCountedByPlaceOnly(t *testing.T) {
	p := adapter(t, t.TempDir(), false, false, "")
	_, err := protocol.NewSignalMessageFromBytes([]byte("3MARKER-MARKER-MARKER"), store.SignalProtobufSerializer.SignalMessage)
	if err == nil {
		t.Fatal("the library read a damaged message")
	}
	signallog.Error("MARKER", them)
	got := files(t, p.spike.dir)[filepath.Join(p.spike.dir, libraryFile)]
	for _, want := range []string{`error: signal serialize/ProtoBufferSerializer.go:`, `error: signal library_test.go:`} {
		if !strings.Contains(got, want) {
			t.Errorf("no %s in %s", want, got)
		}
	}
	if strings.Contains(got, "MARKER") || strings.Contains(got, them.User) {
		t.Errorf("an argument is in the counts: %s", got)
	}
}
