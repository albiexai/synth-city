package main

import (
	"testing"
	"time"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

var selfID = types.JID{User: "15550002222", Device: 7, Server: types.DefaultUserServer}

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
	if got = convert(&events.Message{}); got.Alt != "" {
		t.Errorf("no other form: %q", got.Alt)
	}
	if got = convert(&events.Message{IsEdit: true}); got.Kind != "edit" {
		t.Errorf("an edit: %q", got.Kind)
	}
}
