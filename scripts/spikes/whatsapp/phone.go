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
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/mdp/qrterminal/v3"
	"github.com/rs/zerolog"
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
	hangUp  func()
	codes   func(context.Context) (<-chan whatsmeow.QRChannelItem, error)
	deliver func(context.Context, types.JID, *waE2E.Message, ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error)
	logout  func(context.Context) error
	upload  func(context.Context, []byte, whatsmeow.MediaType) (whatsmeow.UploadResponse, error)
	fetch   func(context.Context, whatsmeow.DownloadableMessage, whatsmeow.File) error

	// The reconnect of link.go.
	lost    chan bool   // true: dial at once
	linking atomic.Bool // a new link, whose restart has no wait
	final   atomic.Bool
	upSince atomic.Int64
	stop    context.CancelFunc
	now     func() time.Time
	after   func(time.Duration) <-chan time.Time // the wait before an attempt
	expire  func(time.Duration) <-chan time.Time // the sign-in limit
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
		// The library cleans old buffer rows beside a decryption. A transaction that takes the
		// write lock at its start waits for that, instead of failing.
		RawQuery: "_pragma=foreign_keys(1)&_pragma=busy_timeout(5000)&_txlock=immediate"}
	db, err := sql.Open("sqlite", at.String())
	if err != nil {
		return nil, err
	}
	box := sqlstore.NewWithDB(db, "sqlite3", sourceLog{s})
	if err := box.Upgrade(ctx); err != nil {
		return nil, err
	}
	device, err := box.GetFirstDevice(ctx)
	if err != nil {
		return nil, err
	}
	s.stores(device)
	client := whatsmeow.NewClient(device, sourceLog{s})
	productSettings(client)
	useSignalLog(s)
	lines := s.contextLog()
	client.BackgroundEventCtx = lines.WithContext(context.Background())
	// The library is about to repeat a message of ours: the other side asked for it.
	client.PreRetryCallback = func(_ *events.Receipt, id types.MessageID, _ int, _ *waE2E.Message) bool {
		s.ofOurs("repeat_started", id, "retry_request")
		return true
	}
	client.SynchronousAck = true            // the receipt waits for the handler
	client.ManualHistorySyncDownload = true // no history download
	client.EnableDecryptedEventBuffer = eventBuffer || s.ownStore
	// 32 bytes more than the limit: a file on the server has padding and a check value.
	client.SetMediaHTTPClient(mediaClient(s.maxDownload+32,
		halfway{http.DefaultTransport.(*http.Transport).Clone(), func() { s.reach("during-upload") }}))
	p := &phone{spike: s, client: client, db: db, up: make(chan struct{}), wait: 2 * time.Minute, show: os.Stdout,
		dial: client.Connect, codes: client.GetQRChannel, deliver: client.SendMessage, logout: client.Logout,
		upload: client.Upload, fetch: client.DownloadToFile, hangUp: client.Disconnect,
		lost: make(chan bool, 1), now: time.Now, after: time.After, expire: time.After}
	client.AddEventHandlerWithSuccessStatus(p.handle)
	return p, nil
}

func (p *phone) handle(evt any) bool {
	p.link(evt)
	switch e := evt.(type) {
	case *events.Message:
		m := convert(e)
		if file, ok := downloadable(e.Message); ok {
			m.fetch = func(ctx context.Context, out *os.File) error { return p.fetch(ctx, file, out) }
		}
		return p.spike.message(m)
	case *events.UndecryptableMessage:
		if p.spike.own {
			return p.spike.message(incoming{Version: "unread"}) // counted only
		}
		p.spike.note("undecryptable", e.Info.ID, "")
	case *events.FBMessage:
		// Protocol 3. The library hands over no transport part, which names the destination
		// of a device-sent message. The own store sees it, but its buffer gets no message id,
		// so no safe link leads to this handler. The mode for an own number accepts none.
		if p.spike.own {
			return p.spike.message(incoming{Version: "v3"})
		}
		p.spike.note("FBMessage", "", "")
	case *events.LoggedOut: // the phone removed the link: forget the chat too
		p.spike.note("LoggedOut", "", "")
		if err := p.spike.forgetPeer(); err != nil {
			log.Print("chosen chat not removed: ", scrub(err.Error()))
		}
	case *events.Receipt:
		for _, id := range e.MessageIDs { // "retry": the other side asks for the message again
			p.spike.ofOurs("receipt", id, cmp.Or(string(e.Type), "delivered"))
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
		Sent: info.Timestamp, FromMe: info.IsFromMe, Group: info.IsGroup, Kind: "other",
		Sender: info.Sender.ToNonAD().String()}
	if info.DeviceSentMeta != nil {
		m.SentTo = bare(info.DeviceSentMeta.DestinationJID)
	}
	m.Shape, m.QuotedID, m.Forwarded, _ = shapeOf(e)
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
		m.Kind = "text"
		m.Text = msg.GetConversation() + msg.GetExtendedTextMessage().GetText()
	case msg.GetImageMessage() != nil:
		m.Kind = "image"
	case msg.GetAudioMessage() != nil:
		m.Kind = "audio"
		if msg.GetAudioMessage().GetPTT() {
			m.Kind = "voice"
		}
	case msg.GetReactionMessage() != nil || msg.GetEncReactionMessage() != nil:
		m.Kind = "reaction"
	}
	return m
}

// downloadable is the file of a message, if it has one.
func downloadable(msg *waE2E.Message) (whatsmeow.DownloadableMessage, bool) {
	_, _, _, file := shapeOf(&events.Message{Message: msg})
	d, ok := file.(whatsmeow.DownloadableMessage)
	return d, ok
}

// Connect links by QR code if necessary. It waits for the Connected event:
// after a new link the library reconnects, and its WaitForConnection then
// returns false at once.
func (p *phone) Connect(ctx context.Context) error {
	var codes <-chan whatsmeow.QRChannelItem
	if p.client.Store.ID == nil {
		p.linking.Store(true)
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
	// After the link: a restart that the library asked for during it waits in p.lost.
	if p.stop == nil {
		var keep context.Context
		keep, p.stop = context.WithCancel(ctx)
		go p.reconnect(keep)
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

func (p *phone) Own() []string { return ownIDs(p.client.Store) }

func (p *phone) NewID() string { return p.client.GenerateMessageID() }

// counted gives a context of the program the logger whose lines are counted.
func (p *phone) counted(ctx context.Context) context.Context {
	return zerolog.Ctx(p.client.BackgroundEventCtx).WithContext(ctx)
}

func (p *phone) Send(ctx context.Context, to, id, text string) (time.Time, error) {
	jid, err := types.ParseJID(to)
	if err != nil {
		return time.Time{}, err
	}
	resp, err := p.deliver(p.counted(ctx), jid, &waE2E.Message{Conversation: proto.String(text)},
		whatsmeow.SendRequestExtra{ID: id})
	return resp.Timestamp, err
}

// errUpload stands for the library's error. That error can hold the address of the upload, which
// carries the media login of the session.
var errUpload = errors.New("upload failed")

// SendFile uploads the file, then sends the message that points to it.
func (p *phone) SendFile(ctx context.Context, to, id string, file trial) (time.Time, error) {
	jid, err := types.ParseJID(to)
	if err != nil {
		return time.Time{}, err
	}
	kind := whatsmeow.MediaDocument
	if file.Type == "image/jpeg" {
		kind = whatsmeow.MediaImage
	}
	ctx = p.counted(ctx)
	up, err := p.upload(ctx, file.Data, kind)
	if err != nil {
		return time.Time{}, errUpload
	}
	msg := &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{URL: &up.URL, DirectPath: &up.DirectPath,
		MediaKey: up.MediaKey, FileEncSHA256: up.FileEncSHA256, FileSHA256: up.FileSHA256, FileLength: &up.FileLength,
		Mimetype: &file.Type, FileName: &file.Name, Title: &file.Name}}
	if kind == whatsmeow.MediaImage {
		msg = &waE2E.Message{ImageMessage: &waE2E.ImageMessage{URL: &up.URL, DirectPath: &up.DirectPath,
			MediaKey: up.MediaKey, FileEncSHA256: up.FileEncSHA256, FileSHA256: up.FileSHA256, FileLength: &up.FileLength,
			Mimetype: &file.Type, Width: new(uint32(64)), Height: new(uint32(64))}}
	}
	resp, err := p.deliver(ctx, jid, msg, whatsmeow.SendRequestExtra{ID: id})
	return resp.Timestamp, err
}

func (p *phone) Linked() bool { return p.client.Store.ID != nil }

// Unlink logs the device out, then deletes the session. The results stay.
// When the logout fails, the session stays, so that you can try again.
func (p *phone) Unlink(ctx context.Context) error {
	p.halt()
	if err := p.logout(p.counted(ctx)); err != nil {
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

// halt ends the reconnect.
func (p *phone) halt() {
	if p.stop != nil {
		p.stop()
	}
}

func (p *phone) Close() error {
	p.halt()
	p.client.Disconnect()
	return p.db.Close()
}
