// Package filter decides which WhatsApp messages reach the factory: the owner's,
// and nothing else.
package filter

import (
	"context"
	"regexp"
	"slices"
	"strings"
	"time"

	"go.mau.fi/whatsmeow/types"

	"synth.local/whatsapp/internal/factory"
)

// The factory's code form. It is ASCII only: a case-blind pattern would also
// take letters of other alphabets for K and S.
var codeForm = regexp.MustCompile(`^[Ll][Ii][Nn][Kk]-[2-9A-HJ-NP-Za-hj-np-z]{8}$`)

// Incoming is one message: what its envelope says, and its content on demand.
// The two forms of the chat are the phone number and the internal id, without a
// device. In a one-to-one chat they also name the other person.
type Incoming struct {
	ID        string
	Chat, Alt string // Alt can be empty
	Sent      time.Time
	FromMe    bool
	Replayed  bool           // history, by the library's own mark
	Content   func() Content // only Decide calls it, after the chat checks
}

// Content is what a message says.
type Content struct {
	Kind      string // text, image, voice, reaction or other; empty says nothing
	Text      string // only of the kind text
	Forwarded bool
	Change    string // edited or deleted
	Target    string // the id of the changed message
}

// Decision is what becomes of a message. A message that is not forwarded has
// only a fixed Reason and Err, so no log of a Decision can name its sender.
type Decision struct {
	Forward bool
	Reason  string
	Change  string // edited or deleted: Event then has the id of the original
	Event   factory.Inbound
	Err     error // of a failed id lookup; log a fixed event name, never its text
}

// Filter decides for one linked account.
type Filter struct {
	OwnNumber bool
	Own       []string // our own chat, in each id form
	Linked    func(chat string) bool
	IDs       interface {
		IsOurs(ctx context.Context, id string) (bool, error)
	}
}

func drop(reason string) Decision { return Decision{Reason: reason} }

// Decide says whether the message goes to the factory.
func (f *Filter) Decide(m Incoming) Decision {
	if m.Replayed {
		return drop("history")
	}
	// An old message that is live goes on: the factory tells the owner.
	user, server, _ := strings.Cut(m.Chat, "@")
	if user == "" || (server != types.DefaultUserServer && server != types.HiddenUserServer) {
		return drop("not_one_to_one")
	}
	if d := f.ours(m.ID); d.Reason != "" {
		return d
	}
	if f.OwnNumber && (!m.FromMe || !slices.Contains(f.Own, m.Chat) || m.Alt != "" && !slices.Contains(f.Own, m.Alt)) {
		return drop("other_chat")
	}
	if !f.OwnNumber && m.FromMe {
		return drop("from_me")
	}
	// The factory knows a linked chat by one form, so send that one as the key.
	forms := []string{m.Chat, m.Alt}
	if f.OwnNumber {
		forms = append(forms, f.Own...)
	}
	key, linked := m.Chat, false
	for _, form := range forms {
		if form != "" && f.Linked(form) {
			key, linked = form, true
			break
		}
	}
	content := m.Content()
	if content.Kind == "" {
		return drop("no_content")
	}
	// A code counts only as a text message that was typed now.
	typed := content.Kind == "text" && !content.Forwarded && content.Change == ""
	if !linked && !(typed && codeForm.MatchString(content.Text)) {
		return drop("unlinked")
	}
	event := factory.Inbound{ChatKey: key, SenderKey: key, ExternalMessageID: m.ID, SentAt: m.Sent,
		ContentKind: content.Kind, EntryMethod: "unknown", Forwarded: content.Forwarded,
		Edited: content.Change == "edited"}
	for _, form := range forms {
		if form != "" && form != key {
			event.SenderAltKey = &form
			break
		}
	}
	switch content.Kind {
	case "text":
		event.EntryMethod, event.Text = "typed", &content.Text
	case "voice":
		event.EntryMethod = "voice"
	}
	if content.Change != "" {
		if d := f.ours(content.Target); d.Reason != "" {
			return d
		}
		event.ExternalMessageID = content.Target
	}
	return Decision{Forward: true, Change: content.Change, Event: event}
}

// ours gives the drop: the id is our own, or nobody can say. Else it is empty.
func (f *Filter) ours(id string) Decision {
	ours, err := f.IDs.IsOurs(context.Background(), id)
	switch {
	case err != nil:
		return Decision{Reason: "lookup_failed", Err: err}
	case ours:
		return drop("own_id")
	}
	return Decision{}
}
