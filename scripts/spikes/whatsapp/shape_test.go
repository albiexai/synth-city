package main

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types/events"
)

// received reads a message as the adapter does.
func received(msg *waE2E.Message) (shape, string, bool) {
	s, quoted, forwarded, _ := shapeOf((&events.Message{RawMessage: msg}).UnwrapRaw())
	return s, quoted, forwarded
}

func TestShapeRecordsEachForm(t *testing.T) {
	quote := &waE2E.ContextInfo{StanzaID: new("Q1"), IsForwarded: new(true)}
	image := &waE2E.ImageMessage{Mimetype: new("image/jpeg"), FileLength: new(uint64(7))}
	marked := func(kind waE2E.MessageAssociation_AssociationType) *waE2E.Message {
		return &waE2E.Message{ImageMessage: image, MessageContextInfo: &waE2E.MessageContextInfo{
			MessageAssociation: &waE2E.MessageAssociation{AssociationType: kind.Enum()}}}
	}
	wrapped := func(msg *waE2E.Message) *waE2E.FutureProofMessage { return &waE2E.FutureProofMessage{Message: msg} }
	for name, c := range map[string]struct {
		msg  *waE2E.Message
		want shape
	}{
		"view once": {&waE2E.Message{ViewOnceMessageV2: wrapped(&waE2E.Message{ImageMessage: image})},
			shape{Kinds: []string{"imageMessage", "viewOnceMessageV2"}, Media: "picture", Type: "image/jpeg", Size: 7, ViewOnce: true}},
		"picture as document": {&waE2E.Message{DocumentWithCaptionMessage: wrapped(&waE2E.Message{
			DocumentMessage: &waE2E.DocumentMessage{Mimetype: new("image/jpeg"), FileLength: new(uint64(9)), ContextInfo: quote}})},
			shape{Kinds: []string{"documentMessage", "documentWithCaptionMessage"}, Media: "document", Type: "image/jpeg", Size: 9, Quoted: true}},
		"GIF": {&waE2E.Message{VideoMessage: &waE2E.VideoMessage{Mimetype: new("video/mp4"), GifPlayback: new(true), ViewOnce: new(true)}},
			shape{Kinds: []string{"videoMessage"}, Media: "video", Type: "video/mp4", ViewOnce: true}},
		"album": {marked(waE2E.MessageAssociation_MEDIA_ALBUM),
			shape{Kinds: []string{"imageMessage", "messageContextInfo"}, Media: "picture", Type: "image/jpeg", Size: 7, Mark: "MEDIA_ALBUM"}},
		"HD": {marked(waE2E.MessageAssociation_HD_IMAGE_DUAL_UPLOAD),
			shape{Kinds: []string{"imageMessage", "messageContextInfo"}, Media: "picture", Type: "image/jpeg", Size: 7, Mark: "HD_IMAGE_DUAL_UPLOAD"}},
		"album child in a closed wrapper": {&waE2E.Message{AssociatedChildMessage: wrapped(marked(waE2E.MessageAssociation_MEDIA_ALBUM))},
			shape{Kinds: []string{"associatedChildMessage", "imageMessage", "messageContextInfo"}, Media: "picture", Type: "image/jpeg", Size: 7, Mark: "MEDIA_ALBUM"}},
		"edited caption": {&waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{Type: waE2E.ProtocolMessage_MESSAGE_EDIT.Enum(),
			EditedMessage: &waE2E.Message{ImageMessage: image}}},
			shape{Kinds: []string{"imageMessage", "protocolMessage"}}},
		"nothing": {nil, shape{}},
	} {
		if got, _, _ := received(c.msg); !reflect.DeepEqual(got, c.want) {
			t.Errorf("%s: got %+v, want %+v", name, got, c.want)
		}
	}
	_, quoted, forwarded := received(&waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{ContextInfo: quote}})
	if quoted != "Q1" || !forwarded {
		t.Errorf("quoted %q, forwarded %v", quoted, forwarded)
	}
}

func TestShapeHoldsNoTextNameKeyOrPerson(t *testing.T) {
	quote := &waE2E.ContextInfo{StanzaID: new("MARKER-id"), Participant: new("MARKER@lid"), MentionedJID: []string{"MARKER@lid"},
		QuotedMessage: &waE2E.Message{Conversation: new("MARKER")}}
	got, _, _ := received(&waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{Mimetype: new("text/plain"),
		FileName: new("MARKER.txt"), Title: new("MARKER"), Caption: new("MARKER"), URL: new("https://MARKER"),
		DirectPath: new("/MARKER"), MediaKey: []byte("MARKER"), FileSHA256: []byte("MARKER"), ContextInfo: quote}})
	data, err := json.Marshal(got)
	if err != nil || strings.Contains(string(data), "MARKER") || !got.Quoted {
		t.Errorf("shape: %s %v", data, err)
	}
}

func TestShapeKeepsOnlyAPlainType(t *testing.T) {
	word := "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
	for stated, want := range map[string]string{
		"":                                "",
		"Text/Plain; charset=utf8":        "text/plain",
		word:                              word,
		"text/plain; name=MARKER":         "text/plain",
		"a marker in words":               "other",
		"text/15550001111":                "other",
		"text/marker@example.com":         "other",
		"text/" + strings.Repeat("m", 90): "other",
	} {
		if got := plainType(stated); got != want {
			t.Errorf("%q: got %q, want %q", stated, got, want)
		}
	}
}
