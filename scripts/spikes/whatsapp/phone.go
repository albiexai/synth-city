// The real library. The receipt waits for the handler, history is not
// downloaded, and the library writes no log: it can hold ids and content.
package main

import (
	"cmp"
	"context"
	"database/sql"
	"errors"
	"fmt"
	"io"
	"log"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/mdp/qrterminal/v3"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/store/sqlstore"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
	_ "modernc.org/sqlite"
)

const sessionFile = "session.db"

type phone struct {
	spike  *spike
	client *whatsmeow.Client
	db     *sql.DB
	up     chan struct{} // closed at the first Connected event
	once   sync.Once
	wait   time.Duration
	show   io.Writer // the terminal, for the QR code

	// The calls that reach WhatsApp. Tests replace them.
	dial    func() error
	codes   func(context.Context) (<-chan whatsmeow.QRChannelItem, error)
	deliver func(context.Context, types.JID, *waE2E.Message, ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error)
	logout  func(context.Context) error
}

// openReal opens the real library. It does not connect: run does that after the
// folder is marked. Tests replace it.
var openReal = func(ctx context.Context, s *spike, eventBuffer bool) (library, error) {
	p, err := openPhone(ctx, s, eventBuffer)
	if err != nil {
		return nil, err
	}
	return p, nil
}

func openPhone(ctx context.Context, s *spike, eventBuffer bool) (*phone, error) {
	at := url.URL{Scheme: "file", Path: filepath.Join(s.dir, sessionFile),
		RawQuery: "_pragma=foreign_keys(1)&_pragma=busy_timeout(5000)"}
	db, err := sql.Open("sqlite", at.String())
	if err != nil {
		return nil, err
	}
	box := sqlstore.NewWithDB(db, "sqlite3", nil)
	if err := box.Upgrade(ctx); err != nil {
		return nil, err
	}
	device, err := box.GetFirstDevice(ctx)
	if err != nil {
		return nil, err
	}
	client := whatsmeow.NewClient(device, nil)
	client.SynchronousAck = true            // the receipt waits for the handler
	client.ManualHistorySyncDownload = true // no history download
	client.EnableDecryptedEventBuffer = eventBuffer
	p := &phone{spike: s, client: client, db: db, up: make(chan struct{}), wait: 2 * time.Minute, show: os.Stdout,
		dial: client.Connect, codes: client.GetQRChannel, deliver: client.SendMessage, logout: client.Logout}
	client.AddEventHandlerWithSuccessStatus(p.handle)
	return p, nil
}

func (p *phone) handle(evt any) bool {
	switch e := evt.(type) {
	case *events.Message:
		return p.spike.message(convert(e))
	case *events.UndecryptableMessage:
		p.spike.note("undecryptable", e.Info.ID, "")
	case *events.LoggedOut: // the phone removed the link: forget the chat too
		p.spike.note("LoggedOut", "", "")
		if err := p.spike.forgetPeer(); err != nil {
			log.Print("chosen chat not removed: ", scrub(err.Error()))
		}
	case *events.Receipt:
		for _, id := range e.MessageIDs {
			p.spike.mu.Lock()
			_, ours := p.spike.ours[id]
			p.spike.mu.Unlock()
			if ours {
				p.spike.note("receipt", id, cmp.Or(string(e.Type), "delivered"))
			}
		}
	default: // every other event: the name of its type only
		if _, ok := evt.(*events.Connected); ok {
			p.once.Do(func() { close(p.up) })
		}
		p.spike.note(strings.TrimPrefix(fmt.Sprintf("%T", evt), "*events."), "", "")
	}
	return true
}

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

// Connect links by QR code if necessary. It waits for the Connected event:
// after a new link the library reconnects, and its WaitForConnection then
// returns false at once.
func (p *phone) Connect(ctx context.Context) error {
	var codes <-chan whatsmeow.QRChannelItem
	if p.client.Store.ID == nil {
		var err error
		if codes, err = p.codes(ctx); err != nil {
			return err
		}
	}
	if err := p.dial(); err != nil {
		return err
	}
	if codes != nil {
		for item := range codes {
			switch item.Event {
			case whatsmeow.QRChannelEventCode:
				qrterminal.GenerateHalfBlock(item.Code, qrterminal.L, p.show)
			case whatsmeow.QRChannelSuccess.Event:
				p.spike.note("linked", "", "")
			default:
				return fmt.Errorf("link failed: %s", item.Event)
			}
		}
	}
	select {
	case <-p.up:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(p.wait):
		return errors.New("not connected in time")
	}
}

func (p *phone) Own() []string {
	own := []string{p.client.Store.GetJID().ToNonAD().String()}
	if lid := p.client.Store.GetLID(); !lid.IsEmpty() {
		own = append(own, lid.ToNonAD().String())
	}
	return own
}

func (p *phone) NewID() string { return p.client.GenerateMessageID() }

func (p *phone) Send(ctx context.Context, to, id, text string) (time.Time, error) {
	jid, err := types.ParseJID(to)
	if err != nil {
		return time.Time{}, err
	}
	resp, err := p.deliver(ctx, jid, &waE2E.Message{Conversation: proto.String(text)},
		whatsmeow.SendRequestExtra{ID: id})
	return resp.Timestamp, err
}

func (p *phone) Linked() bool { return p.client.Store.ID != nil }

// Unlink logs the device out, then deletes the session. The results stay.
// When the logout fails, the session stays, so that you can try again.
func (p *phone) Unlink(ctx context.Context) error {
	if err := p.logout(ctx); err != nil {
		return err
	}
	p.db.Close()
	for _, name := range []string{sessionFile, sessionFile + "-wal", sessionFile + "-shm", sessionFile + "-journal"} {
		if err := os.Remove(filepath.Join(p.spike.dir, name)); err != nil && !os.IsNotExist(err) {
			return err
		}
	}
	return nil
}

func (p *phone) Close() error {
	p.client.Disconnect()
	return p.db.Close()
}
