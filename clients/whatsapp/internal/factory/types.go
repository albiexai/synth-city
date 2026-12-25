package factory

import "time"

// The wire types of the factory's connector routes. They are written from the
// v4.7 conversation plan. The routes are not built yet, so no real factory has
// proven these types; CV-W4 does that. A time must carry a time zone.
//
// Where the plan names no field, the comment says "assumed". No code may take
// authority over an account or a channel from an assumed field. The factory
// takes both from the connector that the token belongs to.

// Protocol is the version of the connector routes that this program speaks.
const Protocol = 1

// Hello is the heartbeat. The first one binds the account.
type Hello struct {
	Protocol   int    `json:"protocol"`
	Version    string `json:"version"`
	AccountKey string `json:"account_key"`
	Status     string `json:"status"`
}

// HelloAnswer answers a Hello.
type HelloAnswer struct {
	OwnNumber   bool      `json:"own_number"`
	LinkedChats []string  `json:"linked_chats"` // assumed: chat keys
	ServerTime  time.Time `json:"server_time"`
}

// Inbound is one message of the owner. Assumed: it has the fields of the
// factory's InboundEvent without the channel and the account.
type Inbound struct {
	ChatKey           string    `json:"chat_key"`
	SenderKey         string    `json:"sender_key"`
	SenderAltKey      *string   `json:"sender_alt_key"`
	ExternalMessageID string    `json:"external_message_id"`
	SentAt            time.Time `json:"sent_at"` // WhatsApp's time
	ContentKind       string    `json:"content_kind"`
	EntryMethod       string    `json:"entry_method"`
	Text              *string   `json:"text"`
	Forwarded         bool      `json:"forwarded"`
	Edited            bool      `json:"edited"`
}

// Part is one leased part of a reply.
type Part struct {
	PartID  int64  `json:"part_id"`
	LeaseID string `json:"lease_id"`
	ChatKey string `json:"chat_key"` // assumed: the plan names no chat field
	Text    string `json:"text"`     // assumed
}

// Result says what became of a leased part: the message id and time of
// WhatsApp, or the failure.
type Result struct {
	LeaseID           string     `json:"lease_id"`
	ExternalMessageID string     `json:"external_message_id,omitempty"`
	SentAt            *time.Time `json:"sent_at,omitempty"` // the time of WhatsApp's server
	Failure           string     `json:"failure,omitempty"`
}
