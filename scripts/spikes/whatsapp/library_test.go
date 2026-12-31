package main

import (
	"context"
	"path/filepath"
	"strings"
	"testing"

	waBinary "go.mau.fi/whatsmeow/binary"
	"go.mau.fi/whatsmeow/proto/waE2E"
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
