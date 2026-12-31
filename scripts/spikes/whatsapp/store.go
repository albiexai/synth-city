// The stores of a run, and the kill points around the library's buffer. In the mode for an own
// number, contact names, chat settings and the message keys of other chats are not stored. With
// -own-store, the buffer keeps only a message of the own account to itself.
package main

import (
	"context"
	"runtime"
	"slices"
	"strings"
	"sync"
	"time"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

// ownMessage is the rule of the mode for an own number: a message that the own account sent to
// itself, as WhatsApp hands it to a linked device. The filter and the own store use it. own
// holds the account in each id form.
func ownMessage(m incoming, own []string) bool {
	in := func(id string) bool { return id != "" && slices.Contains(own, id) }
	return !m.Group && m.FromMe && in(m.Sender) && in(m.SentTo) && m.Kind != "history" && m.Kind != "protocol"
}

// bare is an id without the device.
func bare(id string) string {
	jid, err := types.ParseJID(id)
	if err != nil {
		return ""
	}
	return jid.ToNonAD().String()
}

func ownIDs(device *store.Device) (ids []string) {
	for _, jid := range []types.JID{device.GetJID(), device.GetLID()} {
		if !jid.IsEmpty() {
			ids = append(ids, jid.ToNonAD().String())
		}
	}
	return ids
}

// buffered reads what the library hands to its buffer: protocol 2 with its padding. These
// bytes name no sender. Protocol 3 reads as nothing, because the filter cannot see where such
// a message went: see phone.handle.
func buffered(plaintext []byte) incoming {
	msg, n := &waE2E.Message{}, len(plaintext)
	if n == 0 || int(plaintext[n-1]) > n || proto.Unmarshal(plaintext[:n-int(plaintext[n-1])], msg) != nil {
		return incoming{}
	}
	return convert((&events.Message{RawMessage: msg}).UnwrapRaw())
}

// stores puts the stores of this run on a device, also right after the first link: the library
// sets its own stores again when it saves a new device.
func (s *spike) stores(device *store.Device) {
	wrap := func(device *store.Device) {
		if slices.Contains(commitPoints, s.killAt) {
			device.EventBuffer = &killBuffer{EventBuffer: device.EventBuffer, reach: s.reach}
		}
		if !s.own {
			return
		}
		nothing := &store.NoopStore{}
		device.Contacts, device.ChatSettings = nothing, nothing
		device.MsgSecrets = ownSecrets{device.MsgSecrets, func(chat types.JID) bool {
			return slices.Contains(ownIDs(device), chat.ToNonAD().String())
		}}
		if s.ownStore {
			device.Sessions = senderNote{device.Sessions}
			device.EventBuffer = ownBuffer{device.EventBuffer, device, &s.direct}
		}
	}
	if device.Initialized {
		wrap(device)
	}
	device.Container = relink{device.Container, wrap}
}

type relink struct {
	store.DeviceContainer
	wrap func(*store.Device)
}

func (r relink) PutDevice(ctx context.Context, device *store.Device) error {
	first := !device.Initialized
	err := r.DeviceContainer.PutDevice(ctx, device)
	if first && device.Initialized {
		r.wrap(device)
	}
	device.Container = r // the library puts itself there for a new device
	return err
}

// ownSecrets keeps the message keys of the own chat only.
type ownSecrets struct {
	store.MsgSecretStore
	own func(types.JID) bool
}

func (o ownSecrets) PutMessageSecret(ctx context.Context, chat, sender types.JID, id types.MessageID, secret []byte) error {
	if !o.own(chat) {
		return nil
	}
	return o.MsgSecretStore.PutMessageSecret(ctx, chat, sender, id, secret)
}

func (o ownSecrets) PutMessageSecrets(ctx context.Context, all []store.MessageSecretInsert) error {
	kept := slices.DeleteFunc(slices.Clone(all), func(i store.MessageSecretInsert) bool { return !o.own(i.Chat) })
	return o.MsgSecretStore.PutMessageSecrets(ctx, kept)
}

// sourceLog is the library's log. It writes none of its text. Before each decryption the
// library names the source in a debug line, and only there can the own store learn that a
// message came in a group. The library then decrypts and stores on the same goroutine, so the
// note is kept for that goroutine. Warnings, errors and repeats are in library.go.
type sourceLog struct{ s *spike }

func (l sourceLog) Debugf(format string, args ...any) {
	if format == "Decrypting message from %s" && len(args) == 1 {
		source, _ := args[0].(string) // "chat", or "sender in chat"
		chat := source[strings.LastIndex(source, " ")+1:]
		if strings.HasSuffix(chat, "@"+types.DefaultUserServer) || strings.HasSuffix(chat, "@"+types.HiddenUserServer) {
			l.s.direct.Store(goroutine(), true)
		} else {
			l.s.direct.Delete(goroutine())
		}
		if l.s.own && !slices.Contains(l.s.lib.Own(), bare(chat)) {
			l.s.others.Store(goroutine(), true)
		} else {
			l.s.others.Delete(goroutine())
		}
		return
	}
	l.s.interrupted(format, args)
}

// goroutine is the number of this goroutine, from the first line of its stack.
func goroutine() string {
	buf := make([]byte, 32) // "goroutine 123 [running]:"
	return strings.Fields(string(buf[:runtime.Stack(buf, false)]))[1]
}

type sendersKey struct{}

// senderNote notes whose session a decryption loads. The library hands its buffer no sender,
// but it can decrypt a direct message only with the session of the sender.
type senderNote struct{ store.SessionStore }

func (n senderNote) GetSession(ctx context.Context, address string) ([]byte, error) {
	if seen, ok := ctx.Value(sendersKey{}).(*[]string); ok {
		*seen = append(*seen, address)
	}
	return n.SessionStore.GetSession(ctx, address)
}

// ownBuffer is the own store. For every other message it succeeds and writes no row.
type ownBuffer struct {
	store.EventBuffer
	device *store.Device
	direct *sync.Map // the goroutines whose message is in a one-to-one chat
}

func (b ownBuffer) DoDecryptionTxn(ctx context.Context, fn func(context.Context) error) error {
	return b.EventBuffer.DoDecryptionTxn(ctx, func(ctx context.Context) error {
		return fn(context.WithValue(ctx, sendersKey{}, new([]string)))
	})
}

// fromOwn says that the decryption used sessions of the own account, and no other. Without a
// session, such as for a group, the sender is not known.
func (b ownBuffer) fromOwn(ctx context.Context) bool {
	seen, ok := ctx.Value(sendersKey{}).(*[]string)
	if !ok || len(*seen) == 0 {
		return false
	}
	own := []string{b.device.GetJID().SignalAddressUser(), b.device.GetLID().SignalAddressUser()}
	for _, address := range *seen {
		if user, _, _ := strings.Cut(address, ":"); user == "" || !slices.Contains(own, user) {
			return false
		}
	}
	return true
}

func (b ownBuffer) PutBufferedEvent(ctx context.Context, hash [32]byte, plaintext []byte, at time.Time) error {
	m, own := buffered(plaintext), ownIDs(b.device)
	if _, direct := b.direct.LoadAndDelete(goroutine()); !direct || !b.fromOwn(ctx) || len(own) == 0 {
		return nil
	}
	m.FromMe, m.Sender = true, own[0]
	if !ownMessage(m, own) {
		return nil
	}
	return b.EventBuffer.PutBufferedEvent(ctx, hash, plaintext, at)
}

var commitPoints = []string{"before-commit", "after-commit", "before-clear"}

type commitKey struct{}

// killBuffer reaches the kill points around the buffer, for a numbered message that gets a row.
type killBuffer struct {
	store.EventBuffer
	reach    func(string)
	numbered sync.Map // the hashes of the rows of this run
}

func (k *killBuffer) DoDecryptionTxn(ctx context.Context, fn func(context.Context) error) error {
	hit := new(bool)
	err := k.EventBuffer.DoDecryptionTxn(ctx, func(ctx context.Context) error {
		err := fn(context.WithValue(ctx, commitKey{}, hit))
		if err == nil && *hit {
			k.reach("before-commit")
		}
		return err
	})
	if err == nil && *hit {
		k.reach("after-commit")
	}
	return err
}

func (k *killBuffer) PutBufferedEvent(ctx context.Context, hash [32]byte, plaintext []byte, at time.Time) error {
	if hit, ok := ctx.Value(commitKey{}).(*bool); ok && numbered.MatchString(buffered(plaintext).Text) {
		*hit = true
		k.numbered.Store(hash, true)
	}
	return k.EventBuffer.PutBufferedEvent(ctx, hash, plaintext, at)
}

func (k *killBuffer) ClearBufferedEventPlaintext(ctx context.Context, hash [32]byte) error {
	if _, ok := k.numbered.Load(hash); ok {
		k.reach("before-clear")
	}
	return k.EventBuffer.ClearBufferedEventPlaintext(ctx, hash)
}
