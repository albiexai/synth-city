// The dry run of the buffer options. The library's own buffered decryption runs on a session
// file in the dry folder, with a stand-in for the decryption itself: no key and no phone. It
// shows that the options run. It proves nothing about a real message.
package main

import (
	"context"
	"errors"
	"log"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waAdv"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

// fakeLink gives a device a fake identity, as a link would, and saves it.
func fakeLink(ctx context.Context, device *store.Device, id, lid types.JID) error {
	device.ID, device.LID = &id, lid
	device.Account = &waAdv.ADVSignedDeviceIdentity{Details: []byte{0}, AccountSignature: make([]byte, 64),
		AccountSignatureKey: make([]byte, 32), DeviceSignature: make([]byte, 64)}
	return device.Save(ctx)
}

// dryPhone opens the real adapter without a connection, with a fake link.
func dryPhone(ctx context.Context, s *spike, eventBuffer bool) (*phone, error) {
	p, err := openPhone(ctx, s, eventBuffer)
	if err != nil || p.client.Store.ID != nil {
		return p, err
	}
	id, err := types.ParseJID(fakeSelf)
	if err != nil {
		return nil, err
	}
	id.Device = 1
	return p, fakeLink(ctx, p.client.Store, id, types.EmptyJID)
}

// buffered is one delivery through the library's buffered decryption.
func (f *fake) buffered(m incoming) bool {
	ctx, device := context.Background(), f.phone.client.Store
	decrypt := func(ctx context.Context) ([]byte, error) {
		// The real decryption loads the session of the sender.
		if _, err := device.Sessions.GetSession(ctx, device.ID.SignalAddress().String()); err != nil {
			return nil, err
		}
		msg := &waE2E.Message{Conversation: &m.Text}
		if m.SentTo != "" {
			msg = &waE2E.Message{DeviceSentMessage: &waE2E.DeviceSentMessage{DestinationJID: &m.SentTo, Message: msg}}
		}
		data, err := proto.Marshal(msg)
		return append(data, 1), err // one byte of padding
	}
	// The library names the source before each decryption: the own store needs that line.
	sourceLog{&f.spike.direct}.Debugf("Decrypting message from %s", m.Chat)
	_, hash, err := f.phone.client.DangerousInternals().BufferedDecrypt(ctx, []byte(m.ID), m.Sent, decrypt)
	switch {
	case errors.Is(err, whatsmeow.ErrEventAlreadyProcessed):
		return true
	case err != nil:
		log.Print("not buffered: ", scrub(err.Error()))
		return false
	case !f.spike.message(m):
		return false
	}
	if err := device.EventBuffer.ClearBufferedEventPlaintext(ctx, hash); err != nil {
		log.Print("not emptied: ", scrub(err.Error()))
	}
	return true
}
