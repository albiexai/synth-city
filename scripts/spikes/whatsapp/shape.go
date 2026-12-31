package main

import (
	"cmp"
	"regexp"
	"slices"
	"strings"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/reflect/protoreflect"
)

// shape is what the result file says about a message: the names of the schema, numbers and
// marks. Do not add a field for text, a name, a key, an id or a file name.
type shape struct {
	Kinds      []string `json:"kinds,omitempty"` // every field that is present, also inside a wrapper
	Media      string   `json:"media,omitempty"`
	Type       string   `json:"type,omitempty"` // as the sender states it
	Size       uint64   `json:"size,omitempty"` // as the sender states it
	ViewOnce   bool     `json:"view_once,omitempty"`
	Mark       string   `json:"mark,omitempty"` // the association: an album or an HD upload
	Quoted     bool     `json:"quoted,omitempty"`
	QuotedOurs bool     `json:"quoted_ours,omitempty"`
}

type withContext interface{ GetContextInfo() *waE2E.ContextInfo }

// attached is a message with a file: an image, a video, a document, audio or a sticker.
type attached interface {
	GetMimetype() string
	GetFileLength() uint64
}

var mimeType = regexp.MustCompile(`^[a-z]+/[a-z0-9][a-z0-9.+-]{0,80}$`)

// plainType drops the parameters of a stated type. The sender chooses the text, so anything
// that is not a plain type, or that looks like a number or an account, becomes "other".
func plainType(stated string) string {
	if stated == "" {
		return ""
	}
	t, _, _ := strings.Cut(stated, ";")
	t = strings.ToLower(strings.TrimSpace(t))
	if !mimeType.MatchString(t) || accounts.MatchString(t) {
		return "other"
	}
	return t
}

// kinds collects the names of the fields that are present, and those inside each wrapper.
func kinds(m protoreflect.Message, into *[]string) {
	m.Range(func(field protoreflect.FieldDescriptor, value protoreflect.Value) bool {
		*into = append(*into, string(field.Name()))
		if field.Message() != nil && !field.IsList() && !field.IsMap() {
			inner := value.Message()
			for _, name := range []protoreflect.Name{"message", "editedMessage"} {
				next := inner.Descriptor().Fields().ByName(name)
				if next != nil && next.Message() != nil && next.Message().FullName() == m.Descriptor().FullName() && inner.Has(next) {
					kinds(inner.Get(next).Message(), into)
				}
			}
		}
		return true
	})
	if len(m.GetUnknown()) > 0 {
		*into = append(*into, "unknown") // newer than this library
	}
}

// inside opens the wrappers that the library leaves closed, such as the one around an album
// or HD child.
func inside(msg *waE2E.Message) *waE2E.Message {
	body := msg.ProtoReflect()
	fields := body.Descriptor().Fields()
	for i := range fields.Len() {
		if field := fields.Get(i); field.Message() != nil && !field.IsList() && body.Has(field) {
			if wrapper, ok := body.Get(field).Message().Interface().(*waE2E.FutureProofMessage); ok && wrapper.GetMessage() != nil {
				return inside(wrapper.GetMessage())
			}
		}
	}
	return msg
}

func markOf(msg *waE2E.Message) waE2E.MessageAssociation_AssociationType {
	return msg.GetMessageContextInfo().GetMessageAssociation().GetAssociationType()
}

// shapeOf reads a message. It also returns the quoted id, which only the filter may see, and
// the file, if the message has one.
func shapeOf(e *events.Message) (s shape, quoted string, forwarded bool, file attached) {
	raw := e.RawMessage
	if raw == nil {
		raw = e.Message
	}
	if raw != nil {
		kinds(raw.ProtoReflect(), &s.Kinds)
		slices.Sort(s.Kinds)
		s.Kinds = slices.Compact(s.Kinds)
	}
	s.ViewOnce = e.IsViewOnce
	if e.Message == nil {
		return s, "", false, nil
	}
	content := inside(e.Message)
	if mark := cmp.Or(markOf(content), markOf(e.Message)); mark != 0 {
		s.Mark = mark.String()
	}
	body := content.ProtoReflect()
	// In the order of the schema, so a message with two contents reads the same each time.
	for i := range body.Descriptor().Fields().Len() {
		field := body.Descriptor().Fields().Get(i)
		if field.Message() == nil || field.IsList() || field.IsMap() || !body.Has(field) {
			continue
		}
		part := body.Get(field).Message().Interface()
		if c, ok := part.(withContext); ok {
			info := c.GetContextInfo()
			if id := info.GetStanzaID(); id != "" {
				quoted = id
			}
			forwarded = forwarded || info.GetIsForwarded()
		}
		if a, ok := part.(attached); ok {
			file = a
			name := strings.TrimSuffix(string(field.Name()), "Message")
			s.Media = map[string]string{"image": "picture"}[name]
			if s.Media == "" {
				s.Media = name
			}
			s.Type, s.Size = plainType(a.GetMimetype()), a.GetFileLength()
			if once, ok := part.(interface{ GetViewOnce() bool }); ok {
				s.ViewOnce = s.ViewOnce || once.GetViewOnce()
			}
		}
	}
	s.Quoted = quoted != ""
	return s, quoted, forwarded, file
}
