package filter

import (
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// The names of the library's marks and the shapes of its messages come from the
// source of the pinned version. The trial has not confirmed them, nor that
// WhatsApp sends the messages that FromEvent drops.

// FromEvent reads a message of the library into the input of the filter. False
// means: drop it, its envelope does not show who wrote it, or to whom. The
// Incoming is then empty, and Decide drops that too.
func FromEvent(e *events.Message) (Incoming, bool) {
	info := e.Info
	chat, alt := info.Chat.ToNonAD(), info.SenderAlt.ToNonAD()
	if info.IsFromMe {
		alt = info.RecipientAlt.ToNonAD()
		// Without a recipient the library puts our own chat.
		if info.Category == "peer" || !sentTo(info.DeviceSentMeta, chat, alt) {
			return Incoming{}, false
		}
	} else if info.Sender.ToNonAD() != chat && alt != chat {
		// A chatbot's message in a chat of the owner has that chat, and its own sender.
		return Incoming{}, false
	}
	return Incoming{ID: info.ID, Chat: chat.String(), Alt: alt.String(), Sent: info.Timestamp, FromMe: info.IsFromMe,
		Replayed: e.SourceWebMsg != nil || e.UnavailableRequestID != "",
		Content: func() Content {
			c := contentOf(e)
			// The library takes this wrapper off, and its text has no forwarded mark.
			c.Forwarded = c.Forwarded || e.IsBotForwarded
			return c
		}}, true
}

// sentTo says that the message has no device-sent destination, or that the
// destination is this chat.
func sentTo(meta *types.DeviceSentMeta, chat, alt types.JID) bool {
	if meta == nil {
		return true
	}
	to, err := types.ParseJID(meta.DestinationJID)
	return err == nil && to.User != "" && (to.ToNonAD() == chat || to.ToNonAD() == alt)
}

// contentOf keeps an edit and a deletion apart from a new message. Every other
// protocol message of the library says nothing.
func contentOf(e *events.Message) Content {
	msg := e.Message
	if p := msg.GetProtocolMessage(); p != nil {
		target := p.GetKey().GetID()
		// REVOKE is the zero value, so look that a type is there.
		if p.Type == nil || target == "" {
			return Content{}
		}
		switch p.GetType() {
		case waE2E.ProtocolMessage_REVOKE:
			return Content{Kind: "other", Change: "deleted", Target: target}
		case waE2E.ProtocolMessage_MESSAGE_EDIT:
			return edited(said(p.GetEditedMessage()), target)
		}
		return Content{}
	}
	// The new text of this form of edit is encrypted a second time.
	if s := msg.GetSecretEncryptedMessage(); s.GetSecretEncType() == waE2E.SecretEncryptedMessage_MESSAGE_EDIT {
		if target := s.GetTargetMessageKey().GetID(); target != "" {
			return edited(Content{}, target)
		}
		return Content{}
	}
	if e.IsEdit {
		return edited(said(msg), e.Info.ID)
	}
	return said(msg)
}

// edited marks the content as the new form of the target. An edit keeps a kind:
// Decide drops content without one, and then the old words would stand.
func edited(c Content, target string) Content {
	if c.Kind == "" {
		c.Kind = "other"
	}
	c.Change, c.Target = "edited", target
	return c
}

// said reads the kind, and the text of a text message only.
func said(msg *waE2E.Message) Content {
	switch {
	case msg.GetConversation() != "" || msg.GetExtendedTextMessage() != nil:
		return Content{Kind: "text", Text: msg.GetConversation() + msg.GetExtendedTextMessage().GetText(),
			Forwarded: msg.GetExtendedTextMessage().GetContextInfo().GetIsForwarded()}
	case msg.GetImageMessage() != nil:
		return Content{Kind: "image", Forwarded: msg.GetImageMessage().GetContextInfo().GetIsForwarded()}
	case msg.GetAudioMessage().GetPTT():
		return Content{Kind: "voice", Forwarded: msg.GetAudioMessage().GetContextInfo().GetIsForwarded()}
	case msg.GetReactionMessage() != nil || msg.GetEncReactionMessage() != nil:
		return Content{Kind: "reaction"}
	case msg == nil || msg.GetSenderKeyDistributionMessage() != nil:
		return Content{}
	}
	return Content{Kind: "other"}
}
