// The mapping from the real library's messages. CV-X2a5 adds the connection.
package main

import (
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types/events"
)

// convert keeps the fields that the filter needs. Own ids lose the device part.
// It takes the text of a text message only.
func convert(e *events.Message) incoming {
	info, msg := e.Info, e.Message
	alt := info.SenderAlt
	if info.IsFromMe {
		alt = info.RecipientAlt
	}
	m := incoming{ID: info.ID, Chat: info.Chat.ToNonAD().String(), Alt: alt.ToNonAD().String(),
		Sent: info.Timestamp, FromMe: info.IsFromMe, Group: info.IsGroup, Kind: "other"}
	var about *waE2E.ContextInfo
	switch {
	case msg.GetProtocolMessage() != nil:
		switch msg.GetProtocolMessage().GetType() {
		case waE2E.ProtocolMessage_REVOKE:
			m.Kind = "revoke"
		case waE2E.ProtocolMessage_MESSAGE_EDIT:
			m.Kind = "edit"
		case waE2E.ProtocolMessage_HISTORY_SYNC_NOTIFICATION:
			m.Kind = "history"
		default:
			m.Kind = "protocol"
		}
	case e.IsEdit:
		m.Kind = "edit"
	case msg.GetConversation() != "" || msg.GetExtendedTextMessage() != nil:
		m.Kind, about = "text", msg.GetExtendedTextMessage().GetContextInfo()
		m.Text = msg.GetConversation() + msg.GetExtendedTextMessage().GetText()
	case msg.GetImageMessage() != nil:
		m.Kind, about = "image", msg.GetImageMessage().GetContextInfo()
	case msg.GetAudioMessage() != nil:
		m.Kind, about = "audio", msg.GetAudioMessage().GetContextInfo()
		if msg.GetAudioMessage().GetPTT() {
			m.Kind = "voice"
		}
	case msg.GetReactionMessage() != nil || msg.GetEncReactionMessage() != nil:
		m.Kind = "reaction"
	}
	m.Forwarded = about.GetIsForwarded()
	return m
}
