package filter

import (
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	waBinary "go.mau.fi/whatsmeow/binary"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/proto/waWeb"
	wastore "go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

const bot = "867051314767696@bot"

func jid(s string) types.JID {
	j, _ := types.ParseJID(s)
	return j
}

func str(s string) *string { return &s }

// event is a message as the library gives it: it takes the wrappers off.
func event(chat string, fromMe bool, raw *waE2E.Message) *events.Message {
	return (&events.Message{RawMessage: raw, Info: types.MessageInfo{ID: "M1", Timestamp: time.Unix(1_800_000_000, 0),
		MessageSource: types.MessageSource{Chat: jid(chat), Sender: jid(chat), IsFromMe: fromMe}}}).UnwrapRaw()
}

func hello() *waE2E.Message { return &waE2E.Message{Conversation: str("hello")} }

// parsed is a message whose envelope the library's own parser reads.
func parsed(t *testing.T, attrs waBinary.Attrs, children ...waBinary.Node) *events.Message {
	t.Helper()
	own := jid(me)
	client := whatsmeow.NewClient(&wastore.Device{ID: &own, LID: jid(meLID)}, nil)
	attrs["id"], attrs["t"] = "M1", "1800000000"
	info, err := client.DangerousInternals().ParseMessageInfo(
		&waBinary.Node{Tag: "message", Attrs: attrs, Content: children})
	if err != nil {
		t.Fatal(err)
	}
	return (&events.Message{Info: *info, RawMessage: hello()}).UnwrapRaw()
}

// read is the content of a message that the reader does not drop.
func read(t *testing.T, e *events.Message) Content {
	t.Helper()
	m, ok := FromEvent(e)
	if !ok {
		t.Fatal("the reader dropped the message")
	}
	return m.Content()
}

// taken says that the reader keeps the message. A dropped one is empty, so the
// filter drops it too.
func taken(t *testing.T, e *events.Message, want bool) {
	t.Helper()
	m, ok := FromEvent(e)
	if ok != want {
		t.Errorf("from %v in %v: taken %v, want %v", e.Info.Sender, e.Info.Chat, ok, want)
	}
	if !ok {
		dropped(t, filter(false), m, "not_one_to_one")
	}
}

func TestEventKinds(t *testing.T) {
	yes := true
	forward := &waE2E.ContextInfo{IsForwarded: &yes}
	for _, c := range []struct {
		raw  *waE2E.Message
		want Content
	}{
		{hello(), Content{Kind: "text", Text: "hello"}},
		{&waE2E.Message{ExtendedTextMessage: &waE2E.ExtendedTextMessage{Text: str("hi"), ContextInfo: forward}},
			Content{Kind: "text", Text: "hi", Forwarded: true}},
		{&waE2E.Message{ImageMessage: &waE2E.ImageMessage{Caption: str("link-ABCD2345"), ContextInfo: forward}},
			Content{Kind: "image", Forwarded: true}},
		{&waE2E.Message{AudioMessage: &waE2E.AudioMessage{PTT: &yes, ContextInfo: forward}}, Content{Kind: "voice", Forwarded: true}},
		{&waE2E.Message{AudioMessage: &waE2E.AudioMessage{}}, Content{Kind: "other"}},
		{&waE2E.Message{ReactionMessage: &waE2E.ReactionMessage{Text: str("x")}}, Content{Kind: "reaction"}},
		{&waE2E.Message{EncReactionMessage: &waE2E.EncReactionMessage{}}, Content{Kind: "reaction"}},
		{&waE2E.Message{StickerMessage: &waE2E.StickerMessage{}}, Content{Kind: "other"}},
		{nil, Content{}},
		{&waE2E.Message{SenderKeyDistributionMessage: &waE2E.SenderKeyDistributionMessage{}}, Content{}},
	} {
		if got := read(t, event(owner, false, c.raw)); got != c.want {
			t.Errorf("%v: %+v, want %+v", c.raw, got, c.want)
		}
	}
}

func protocol(kind *waE2E.ProtocolMessage_Type, id string, edited *waE2E.Message) *waE2E.Message {
	return &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{Type: kind,
		Key: &waCommon.MessageKey{ID: str(id)}, EditedMessage: edited}}
}

func wrapped(msg *waE2E.Message) *waE2E.Message {
	return &waE2E.Message{EditedMessage: &waE2E.FutureProofMessage{Message: msg}}
}

func secretEdit(id string) *waE2E.Message {
	return &waE2E.Message{SecretEncryptedMessage: &waE2E.SecretEncryptedMessage{
		SecretEncType:    waE2E.SecretEncryptedMessage_MESSAGE_EDIT.Enum(),
		TargetMessageKey: &waCommon.MessageKey{ID: str(id)}}}
}

func TestEditsAndDeletionsAreChanges(t *testing.T) {
	edit, revoke := waE2E.ProtocolMessage_MESSAGE_EDIT.Enum(), waE2E.ProtocolMessage_REVOKE.Enum()
	keyOnly := &waE2E.Message{SenderKeyDistributionMessage: &waE2E.SenderKeyDistributionMessage{}}
	for _, c := range []struct {
		raw  *waE2E.Message
		want Content
	}{
		{wrapped(protocol(edit, "FIRST", hello())), Content{Kind: "text", Text: "hello", Change: "edited", Target: "FIRST"}},
		{protocol(revoke, "FIRST", nil), Content{Kind: "other", Change: "deleted", Target: "FIRST"}},
		{secretEdit("FIRST"), Content{Kind: "other", Change: "edited", Target: "FIRST"}},
		// An edit keeps a kind, or the filter would drop it and the old words would stand.
		{protocol(edit, "FIRST", keyOnly), Content{Kind: "other", Change: "edited", Target: "FIRST"}},
		{wrapped(hello()), Content{Kind: "text", Text: "hello", Change: "edited", Target: "M1"}},
		{wrapped(keyOnly), Content{Kind: "other", Change: "edited", Target: "M1"}},
		// REVOKE is the zero value, so a message without a type would read as one.
		{protocol(nil, "FIRST", nil), Content{}},
		{protocol(revoke, "", nil), Content{}},
		{protocol(waE2E.ProtocolMessage_HISTORY_SYNC_NOTIFICATION.Enum(), "FIRST", nil), Content{}},
		{secretEdit(""), Content{}},
	} {
		if got := read(t, event(owner, false, c.raw)); got != c.want {
			t.Errorf("%v: %+v, want %+v", c.raw, got, c.want)
		}
	}
}

func TestReplayedHistoryIsMarked(t *testing.T) {
	history, asked := event(owner, false, hello()), event(owner, false, hello())
	history.SourceWebMsg, asked.UnavailableRequestID = &waWeb.WebMessageInfo{}, "R1"
	for e, want := range map[*events.Message]bool{history: true, asked: true, event(owner, false, hello()): false} {
		if m, _ := FromEvent(e); m.Replayed != want {
			t.Errorf("replayed %v, want %v", m.Replayed, want)
		}
	}
}

func TestBothIdFormsAreRead(t *testing.T) {
	in := event(ownerLID, false, hello())
	in.Info.SenderAlt = jid("15550000002:7@s.whatsapp.net")
	out := event(meLID, true, hello())
	out.Info.RecipientAlt = jid(me)
	for _, c := range []struct {
		event     *events.Message
		chat, alt string
	}{{in, ownerLID, owner}, {out, meLID, me}} {
		c.event.Info.Chat.Device = 7 // the chat is read without its device
		m, ok := FromEvent(c.event)
		if !ok || m.ID != "M1" || m.Chat != c.chat || m.Alt != c.alt || m.FromMe != c.event.Info.IsFromMe ||
			!m.Sent.Equal(c.event.Info.Timestamp) {
			t.Errorf("%+v, taken %v", m, ok)
		}
	}
}

func TestBotMessageInTheOwnersChatIsDropped(t *testing.T) {
	meta := waBinary.Node{Tag: "meta", Attrs: waBinary.Attrs{"target_chat_jid": jid(owner)}}
	fromBot := parsed(t, waBinary.Attrs{"from": jid(bot)}, meta)
	if fromBot.Info.Chat != jid(owner) || fromBot.Info.IsFromMe {
		t.Fatalf("the library no longer puts the bot in the owner's chat: %+v", fromBot.Info.MessageSource)
	}
	taken(t, fromBot, false)
	taken(t, parsed(t, waBinary.Attrs{"from": jid(owner)}), true)
	// The chat and the sender of one person can have different forms.
	mixed := event(owner, false, hello())
	mixed.Info.Sender, mixed.Info.SenderAlt = jid(ownerLID), jid(owner)
	taken(t, mixed, true)
}

func TestOwnMessageWithoutRecipient(t *testing.T) {
	// Without a recipient the library puts our own chat.
	peer := parsed(t, waBinary.Attrs{"from": jid(me), "category": "peer"})
	if peer.Info.Chat != jid(me) || !peer.Info.IsFromMe {
		t.Fatalf("the library no longer puts our own chat: %+v", peer.Info.MessageSource)
	}
	taken(t, peer, false)
	taken(t, parsed(t, waBinary.Attrs{"from": jid(me)}), true)
	for destination, want := range map[string]bool{me: true, meLID: true, "15550000001:7@s.whatsapp.net": true, "900000001:7@lid": true, other: false, "": false, "15550000001:x@s.whatsapp.net": false} {
		e := event(me, true, &waE2E.Message{DeviceSentMessage: &waE2E.DeviceSentMessage{
			DestinationJID: str(destination), Message: hello()}})
		if destination != "" { // an empty one must not match an empty alternative
			e.Info.RecipientAlt = jid(meLID)
		}
		taken(t, e, want)
	}
	// The library puts our own chat when the recipient is missing. It still
	// reads the alternative, so both it and the destination can name a friend.
	friend := parsed(t, waBinary.Attrs{"from": jid(me), "peer_recipient_lid": jid("900000003@lid")})
	friend.Info.DeviceSentMeta = &types.DeviceSentMeta{DestinationJID: "900000003@lid"}
	m, _ := FromEvent(friend)
	dropped(t, filter(true), m, "other_chat")
}

func TestForwardedBotAnswerIsNotTyped(t *testing.T) {
	raw := &waE2E.Message{BotForwardedMessage: &waE2E.FutureProofMessage{
		Message: &waE2E.Message{Conversation: str("link-ABCD2345")}}}
	m, _ := FromEvent(event(other, false, raw))
	dropped(t, filter(false), m, "unlinked")
	m, _ = FromEvent(event(owner, false, raw))
	if !forwarded(t, filter(false), m).Event.Forwarded {
		t.Error("a forwarded answer of a bot is not marked")
	}
	edit := event(owner, false, wrapped(hello()))
	edit.IsBotForwarded = true
	if !read(t, edit).Forwarded {
		t.Error("an edit of a bot's forwarded answer is not marked")
	}
}
