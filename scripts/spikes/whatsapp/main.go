// Command whatsapp-spike is the throwaway WhatsApp spike (CV-X2a). W1 deletes it.
//
// README.md says how to run the trial with a phone.
//
// The result file holds ids and times. It never holds message text, a phone
// number or an account id.
//
//	go run . -dry -state DIR -send 3              # fake library, no phone
//	go run . -dry -state DIR -send 3 -own         # the "message yourself" chat
//	go run . -dry -state DIR -send 3 -twice       # one more, sent twice with one id
//	go run . -dry -state DIR -send 3 -kill before-send # also: after-send, before-store, in-handler
//	go run . -dry -state DIR -files -kill during-upload
//	go run . -dry -state DIR -files               # a picture, a PDF and the text files
//	go run . -dry -state DIR -send 3 -lose-answer 1
//	go run . -dry -state DIR -own -own-store -send 3 # also -kill before-commit
//	go run . -new-test-folder -state DIR          # before -event-buffer
//
// Run it again with the same -state folder after a kill. It sends each
// unfinished message again with the same id.
package main

import (
	"bytes"
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

const (
	resultFile = "results.jsonl"
	peerFile   = "peer"   // separate number: the owner's chat, so a restart knows it
	countFile  = "counts" // own number: messages by buffer mode and protocol version
	fakeOwner  = "15550001111@s.whatsapp.net"
	fakeSelf   = "15550002222@s.whatsapp.net"
)

var (
	numbered = regexp.MustCompile(`^spike-(\d+)$`)
	accounts = regexp.MustCompile(`\S*@\S+|\d{5,}`)
)

// An address can carry a login, so no printed error keeps one.
var addresses = regexp.MustCompile(`[a-zA-Z][a-zA-Z0-9+.-]*://\S+`)

func scrub(text string) string {
	return accounts.ReplaceAllString(addresses.ReplaceAllString(text, "#"), "#")
}

// incoming is one message, with no library types. Only Text holds content.
type incoming struct {
	ID, Chat, Alt, Kind, Text string
	Sent                      time.Time
	Sender, SentTo            string // who sent it, and where a device-sent message went
	Version                   string // "v3" or "unread"; empty is protocol 2
	FromMe, Group, Forwarded  bool
	Shape                     shape
	QuotedID                  string                                // for the filter only, never recorded
	fetch                     func(context.Context, *os.File) error // nil: no file to download
}

// record is one line of the result file. Do not add a field for text or accounts.
type record struct {
	At        time.Time  `json:"at"`
	Event     string     `json:"event"`
	ID        string     `json:"id,omitempty"`
	N         int        `json:"n,omitempty"`
	Sent      *time.Time `json:"sent,omitempty"` // the channel's time
	Kind      string     `json:"kind,omitempty"`
	Form      string     `json:"id_form,omitempty"` // the server part only
	Detail    string     `json:"detail,omitempty"`
	Forwarded bool       `json:"forwarded,omitempty"`
	Repeat    bool       `json:"repeat,omitempty"`
	Shape     *shape     `json:"shape,omitempty"`
	File      string     `json:"file,omitempty"`     // the kind of a file that we made
	Receiver  string     `json:"receiver,omitempty"` // stored, refused_repeat or answer_lost
	Result    string     `json:"result,omitempty"`   // of a download
	Size      int64      `json:"size,omitempty"`
	Millis    int64      `json:"ms,omitempty"`
}

type library interface {
	Connect(context.Context) error
	Own() []string // our chat, in each id form
	NewID() string
	Send(ctx context.Context, to, id, text string) (time.Time, error)
	SendFile(ctx context.Context, to, id string, file trial) (time.Time, error)
	Linked() bool                 // false: Connect would start a new link
	Unlink(context.Context) error // log out and delete the session
}

type spike struct {
	dir      string
	own      bool
	ownStore bool     // the buffer with our own store
	direct   sync.Map // see sourceLog
	others   sync.Map // goroutines that handle a message of another chat
	logMu    sync.Mutex
	killAt   string
	die      func()
	lib      library
	found    chan struct{} // closed when the peer is known
	kind     string        // "dry=true" or "dry=false", from the first run here
	mode     string        // "own=true" or "own=false", from the same record

	mu         sync.Mutex
	file       *os.File
	peer       []string
	ours       map[string]int // ids we chose, saved before each send
	done, seen map[string]bool
	last       int
	torn       bool // the result file does not end with a line end

	receiver      *receiver
	files         map[string]string // ids of ours that are files, with their kind
	ctx           context.Context   // ends the downloads
	downloads     sync.WaitGroup
	closing       bool // no new download: the program waits for those that run
	maxDownload   int64
	downloadAfter time.Duration
}

// resolve follows links in the part of a path that exists.
func resolve(path string) (string, error) {
	path, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	for rest := ""; ; {
		at, err := filepath.EvalSymlinks(path)
		if err == nil {
			return filepath.Join(at, rest), nil
		}
		if !os.IsNotExist(err) || path == filepath.Dir(path) {
			return "", err
		}
		rest, path = filepath.Join(filepath.Base(path), rest), filepath.Dir(path)
	}
}

// privateFolder makes a folder outside every repository that only the user can read.
func privateFolder(dir string) (string, error) {
	dir, err := resolve(dir)
	if err != nil {
		return "", err
	}
	for at := dir; ; at = filepath.Dir(at) {
		if _, err := os.Lstat(filepath.Join(at, ".git")); err == nil {
			return "", errors.New("the state folder must be outside every repository")
		}
		if at == filepath.Dir(at) {
			break
		}
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return "", err
	}
	return dir, os.Chmod(dir, 0o700)
}

// open makes the state folder private and reads what earlier runs recorded.
func open(dir string, own bool) (*spike, error) {
	dir, err := privateFolder(dir)
	if err != nil {
		return nil, err
	}
	s := &spike{dir: dir, own: own, found: make(chan struct{}),
		ours: map[string]int{}, done: map[string]bool{}, seen: map[string]bool{},
		files: map[string]string{}, ctx: context.Background(), maxDownload: 16 << 20}
	s.die = func() {
		_ = syscall.Kill(os.Getpid(), syscall.SIGKILL)
		select {}
	}
	s.file, err = os.OpenFile(filepath.Join(dir, resultFile), os.O_CREATE|os.O_RDWR|os.O_APPEND, 0o600)
	if err != nil {
		return nil, err
	}
	data, err := os.ReadFile(filepath.Join(dir, resultFile))
	if err != nil {
		return nil, err
	}
	s.torn = len(data) > 0 && data[len(data)-1] != '\n'
	for _, line := range bytes.Split(data, []byte("\n")) {
		var r record
		if json.Unmarshal(line, &r) != nil {
			continue // a line cut by a kill
		}
		switch r.Event {
		case "sending":
			s.ours[r.ID], s.files[r.ID], s.last = r.N, r.File, max(s.last, r.N)
		case "sent":
			s.done[r.ID] = true
		case "input":
			s.seen[r.ID] = true
		case "run":
			var rest string
			s.kind, rest, _ = strings.Cut(r.Detail, " ")
			s.mode, _, _ = strings.Cut(rest, " ")
		}
	}
	if data, err := os.ReadFile(filepath.Join(dir, peerFile)); err == nil {
		if peer := strings.Fields(string(data)); len(peer) > 0 {
			s.peer = peer
			close(s.found)
		}
	}
	if s.receiver, err = openReceiver(filepath.Join(dir, receiverFile)); err != nil {
		return nil, err
	}
	return s, nil
}

// write saves one record to the disk before it returns. The caller holds mu.
func (s *spike) write(r record) error {
	r.At = time.Now().UTC()
	line, err := json.Marshal(r)
	if err != nil {
		return err
	}
	line = append(line, '\n')
	if s.torn {
		line = append([]byte("\n"), line...) // end the cut line first
	}
	_, err = s.file.Write(line)
	s.torn = err != nil
	if err != nil {
		return err
	}
	return s.file.Sync()
}

func (s *spike) note(event, id, detail string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := s.write(record{Event: event, ID: id, Detail: detail}); err != nil {
		log.Print("record failed: ", scrub(err.Error()))
	}
}

func (s *spike) reach(point string) {
	if s.killAt == point {
		s.die()
	}
}

// refuse says why a message is not input. In separate mode the first
// numbered message chooses the peer. An error means that the choice is not saved.
func (s *spike) refuse(m incoming) (string, error) {
	server := m.Chat[strings.LastIndexByte(m.Chat, '@')+1:]
	switch {
	case m.Group || (server != "s.whatsapp.net" && server != "lid"):
		return "not_one_to_one", nil
	case s.own: // ownMessage has decided
	case m.FromMe:
		return "from_me", nil
	case s.peer == nil:
		if !numbered.MatchString(m.Text) {
			return "no_peer_yet", nil
		}
		peer := strings.Fields(m.Chat + " " + m.Alt)
		if err := replace(filepath.Join(s.dir, peerFile), strings.Join(peer, " ")); err != nil {
			return "", err
		}
		s.peer = peer
		close(s.found)
	case !slices.Contains(s.peer, m.Chat) && !slices.Contains(s.peer, m.Alt):
		return "other_chat", nil
	}
	return "", nil
}

// replace writes a file, then renames it: a restart never reads a cut value.
func replace(path, text string) error {
	if err := os.WriteFile(path+".tmp", []byte(text), 0o600); err != nil {
		return err
	}
	return os.Rename(path+".tmp", path)
}

// count adds one delivery in the mode for an own number, by buffer mode and protocol version.
// Of a message that is not accepted, nothing else is kept. The caller holds mu.
func (s *spike) count(m incoming, accepted bool) error {
	key := "off"
	if s.ownStore {
		key = "own_store"
	}
	key += " " + cmp.Or(m.Version, "v2")
	keys := []string{key + " accepted"}
	if !accepted {
		keys = []string{key + " not_accepted"}
		if m.SentTo == "" && m.Version != "unread" {
			keys = append(keys, key+" no_destination")
		}
	}
	return tally(filepath.Join(s.dir, countFile), keys...)
}

// message is the handler. False means: send no receipt to WhatsApp.
func (s *spike) message(m incoming) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.own {
		accepted := ownMessage(m, s.lib.Own())
		if err := s.count(m, accepted); err != nil {
			return false
		}
		if !accepted {
			return true
		}
	}
	// The shape is recorded for each message, also a dropped one. It names no chat.
	form := m.Shape
	_, form.QuotedOurs = s.ours[m.QuotedID]
	if m.Kind == "history" || m.Kind == "protocol" {
		return s.write(record{Event: m.Kind + "_message", Shape: &form}) == nil
	}
	if _, ok := s.ours[m.ID]; ok {
		return s.write(record{Event: "own_reply_dropped", ID: m.ID, Shape: &form}) == nil
	}
	reason, err := s.refuse(m)
	if err != nil {
		log.Print("peer not saved: ", scrub(err.Error()))
		return false
	}
	if reason != "" {
		return s.write(record{Event: "dropped", Detail: reason, Shape: &form}) == nil
	}
	servers := m.Chat[strings.LastIndexByte(m.Chat, '@')+1:]
	if m.Alt != "" {
		servers += "+" + m.Alt[strings.LastIndexByte(m.Alt, '@')+1:]
	}
	r := record{Event: "input", ID: m.ID, Kind: m.Kind, Form: servers, Sent: &m.Sent,
		Forwarded: m.Forwarded, Repeat: s.seen[m.ID], Shape: &form}
	if match := numbered.FindStringSubmatch(m.Text); match != nil {
		r.N, _ = strconv.Atoi(match[1])
	}
	s.reach("before-store") // decrypted and accepted, not stored
	repeat, err := s.receiver.take(m.ID, m.Kind)
	switch {
	case errors.Is(err, errAnswerLost):
		r.Receiver = "answer_lost"
	case err != nil:
		log.Print("not stored: ", scrub(err.Error()))
		return false
	case repeat:
		r.Receiver = "refused_repeat"
	default:
		r.Receiver = "stored"
	}
	if err := s.write(r); err != nil {
		return false
	}
	s.seen[m.ID] = true
	s.reach("in-handler")
	if m.fetch != nil && !repeat && !s.closing {
		s.downloads.Add(1)
		go s.download(m.ID, m.fetch)
	}
	return r.Receiver != "answer_lost" // without an answer, WhatsApp gets no receipt
}

// finishDownloads waits for the downloads. The library may still hand over a message while it
// closes, and a wait must not start beside a new download.
func (s *spike) finishDownloads() {
	s.mu.Lock()
	s.closing = true
	s.mu.Unlock()
	s.downloads.Wait()
}

// download waits for -download-after, then records the result, the size and the time.
func (s *spike) download(id string, fetch func(context.Context, *os.File) error) {
	defer s.downloads.Done()
	r := record{Event: "download", ID: id, Result: "cancelled"}
	select {
	case <-s.ctx.Done():
	case <-time.After(s.downloadAfter):
		begin := time.Now()
		r.Result, r.Size = download(s.ctx, s.dir, fetch)
		r.Millis = time.Since(begin).Milliseconds()
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := s.write(r); err != nil {
		log.Print("record failed: ", scrub(err.Error()))
	}
}

// send sends a numbered text, or with a kind the file of that kind.
func (s *spike) send(ctx context.Context, to, id string, n int, kind string) {
	s.mu.Lock()
	s.ours[id], s.files[id] = n, kind
	err := s.write(record{Event: "sending", ID: id, N: n, File: kind})
	s.mu.Unlock()
	if err != nil {
		log.Print("not sent, record failed: ", scrub(err.Error()))
		return
	}
	s.reach("before-send")
	var at time.Time
	if kind == "" {
		at, err = s.lib.Send(ctx, to, id, fmt.Sprintf("spike-%d", n))
	} else {
		at, err = s.lib.SendFile(ctx, to, id, trialFile(kind))
	}
	if err != nil {
		log.Print("send failed: ", scrub(err.Error()))
		s.note("send_failed", id, "")
		return
	}
	s.reach("after-send")
	s.mu.Lock()
	defer s.mu.Unlock()
	s.done[id] = true
	if err := s.write(record{Event: "sent", ID: id, N: n, Sent: &at, File: kind}); err != nil {
		log.Print("record failed: ", scrub(err.Error()))
	}
}

// run connects, sends unfinished messages again, then sends count new ones.
func (s *spike) run(ctx context.Context, count int, twice, files bool, every time.Duration) error {
	if err := s.lib.Connect(ctx); err != nil {
		return err
	}
	s.mu.Lock()
	var pending []string
	for id := range s.ours {
		if !s.done[id] {
			pending = append(pending, id)
		}
	}
	sort.Slice(pending, func(i, j int) bool { return s.ours[pending[i]] < s.ours[pending[j]] })
	s.mu.Unlock()
	if count == 0 && !twice && !files && len(pending) == 0 {
		return nil
	}
	var to string
	if s.own {
		to = s.lib.Own()[0]
	} else {
		select {
		case <-s.found:
		default:
			log.Print(`waiting: send "spike-1" from the owner's phone`)
		}
		select {
		case <-s.found:
			to = s.peer[0]
		case <-ctx.Done():
			return nil
		}
	}
	for i := 0; i < len(pending) && ctx.Err() == nil; i++ {
		s.send(ctx, to, pending[i], s.ours[pending[i]], s.files[pending[i]])
	}
	for i := 0; i < count && ctx.Err() == nil; i++ {
		s.last++
		s.send(ctx, to, s.lib.NewID(), s.last, "")
		pause(ctx, every)
	}
	for i := 0; files && i < len(fileKinds) && ctx.Err() == nil; i++ {
		s.last++
		id, kind := s.lib.NewID(), fileKinds[i]
		s.send(ctx, to, id, s.last, kind)
		if kind == "pdf" && ctx.Err() == nil {
			s.send(ctx, to, id, s.last, kind) // one file twice with one id
		}
		pause(ctx, every)
	}
	if twice && ctx.Err() == nil {
		s.last++
		id := s.lib.NewID()
		s.send(ctx, to, id, s.last, "")
		if ctx.Err() == nil {
			s.send(ctx, to, id, s.last, "")
		}
	}
	return nil
}

func pause(ctx context.Context, wait time.Duration) {
	select {
	case <-ctx.Done():
	case <-time.After(wait):
	}
}

// unlink connects, logs out, then forgets the chosen chat. When the logout
// fails, every file stays, so that you can try again.
func (s *spike) unlink(ctx context.Context) error {
	if !s.lib.Linked() {
		return errors.New("not linked: nothing to unlink")
	}
	if err := s.lib.Connect(ctx); err != nil {
		return err
	}
	if err := s.lib.Unlink(ctx); err != nil {
		return err
	}
	return s.forgetPeer()
}

// forgetPeer removes the files that name the chosen chat.
func (s *spike) forgetPeer() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, name := range []string{peerFile, peerFile + ".tmp"} {
		if err := os.Remove(filepath.Join(s.dir, name)); err != nil && !os.IsNotExist(err) {
			return err
		}
	}
	return nil
}

// fake is the dry mode. Each send echoes back and gets an answer.
type fake struct {
	spike *spike
	sent  []string
	phone *phone // only with a buffer: its session file, see dry.go
}

// toSelf fills in what a message of the own account to itself carries.
func (f *fake) toSelf(m incoming) incoming {
	if f.spike.own {
		m.FromMe, m.Sender, m.SentTo = true, m.Chat, m.Chat
	}
	return m
}

func (f *fake) Connect(context.Context) error {
	if !f.spike.own {
		f.deliver(incoming{ID: "dry-hello", Chat: fakeOwner, Kind: "text", Text: "spike-0"})
	} else if f.phone != nil { // the same message on each run, for the kill points
		f.deliver(f.toSelf(incoming{ID: "dry-phone", Chat: fakeSelf, Kind: "text", Text: "spike-0"}))
	}
	return nil
}
func (f *fake) Own() []string                { return []string{fakeSelf} }
func (f *fake) NewID() string                { return fmt.Sprintf("dry-%d", time.Now().UnixNano()) }
func (f *fake) Linked() bool                 { return true }
func (f *fake) Unlink(context.Context) error { return nil }

func (f *fake) Send(_ context.Context, to, id, text string) (time.Time, error) {
	f.sent = append(f.sent, id)
	now := time.Now().UTC()
	reply := f.toSelf(incoming{ID: "re-" + id, Chat: to, Kind: "text", Text: text, Sent: now})
	if f.spike.own {
		f.spike.message(f.toSelf(incoming{ID: id, Chat: to, Kind: "text", Text: text}))
	}
	f.deliver(reply)
	f.spike.message(incoming{ID: "group-" + id, Chat: "1@g.us", Group: true, Kind: "text"})
	return now, nil
}

// deliver hands a message over again when it got no receipt, as WhatsApp should. So the dry
// run shows a lost answer with a buffer: without one, a second delivery cannot be decrypted
// and does not reach the program.
func (f *fake) deliver(m incoming) {
	take := f.spike.message
	if f.phone != nil {
		take = f.buffered
	}
	if !take(m) {
		take(m)
	}
}

// SendFile answers with a file that quotes ours. It goes through the real conversion, with a
// marker in every place that may hold a name, a key or text.
func (f *fake) SendFile(_ context.Context, to, id string, file trial) (time.Time, error) {
	f.sent = append(f.sent, id)
	now := time.Now().UTC()
	f.spike.reach("during-upload")
	if f.spike.own {
		f.spike.message(f.toSelf(incoming{ID: id, Chat: to, Kind: "other"}))
	}
	jid, err := types.ParseJID(to)
	if err != nil {
		return time.Time{}, err
	}
	quote := &waE2E.ContextInfo{StanzaID: new(id), Participant: new(marker), QuotedMessage: &waE2E.Message{Conversation: new(marker)}}
	msg := &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{Mimetype: new(file.Type), FileName: new(marker + ".txt"),
		Caption: new(marker), MediaKey: []byte(marker + "-key"), FileLength: new(uint64(len(file.Data))), ContextInfo: quote}}
	if file.Type == "image/jpeg" {
		msg = &waE2E.Message{ImageMessage: &waE2E.ImageMessage{Mimetype: new(file.Type), Caption: new(marker),
			MediaKey: []byte(marker + "-key"), FileLength: new(uint64(len(file.Data))), ContextInfo: quote}}
	}
	if f.spike.own {
		msg = &waE2E.Message{DeviceSentMessage: &waE2E.DeviceSentMessage{DestinationJID: &to, Message: msg}}
	}
	event := &events.Message{Info: types.MessageInfo{ID: "re-" + id, Timestamp: now,
		MessageSource: types.MessageSource{Chat: jid, Sender: jid, IsFromMe: f.spike.own}}, RawMessage: msg}
	reply := convert(event.UnwrapRaw())
	reply.fetch = func(_ context.Context, out *os.File) error {
		_, err := out.Write(file.Data)
		return err
	}
	f.deliver(reply)
	return now, nil
}

func run(ctx context.Context, args []string) error {
	flags := flag.NewFlagSet("whatsapp-spike", flag.ContinueOnError)
	home, err := os.UserHomeDir()
	if err != nil {
		return err
	}
	usual := filepath.Join(home, ".local", "state", "synth-whatsapp-spike")
	dir := flags.String("state", usual, "private folder for the session and the results")
	own := flags.Bool("own", false, `use the owner's "message yourself" chat`)
	dry := flags.Bool("dry", false, "use a fake library; needs its own -state folder")
	count := flags.Int("send", 0, "send this many numbered messages")
	twice := flags.Bool("twice", false, "send one message twice with one id")
	every := flags.Duration("every", 2*time.Second, "pause between sends")
	kill := flags.String("kill", "", "SIGKILL this program at: before-send, after-send, during-upload, before-store, in-handler, before-commit, after-commit or before-clear")
	ownStore := flags.Bool("own-store", false, "with -own: the buffer with our own store, which keeps only a message to yourself until the handler succeeds")
	newTest := flags.Bool("new-test-folder", false, "mark a new -state folder for a test account, then stop; -event-buffer needs it")
	buffer := flags.Bool("event-buffer", false, "EXPERIMENT, test accounts and numbered messages only: the session file holds message text until the handler succeeds")
	unlink := flags.Bool("unlink", false, "log out and delete the session")
	files := flags.Bool("files", false, "send a picture, a PDF and each kind of text file; the PDF twice with one id")
	maxDownload := flags.Int64("max-download", 16<<20, "the size limit of a download, in bytes")
	after := flags.Duration("download-after", 0, "wait before the download of a received file")
	lose := flags.Int("lose-answer", 0, "the receiver loses its answer for this many new messages")
	if err := flags.Parse(args); err != nil {
		return err
	}
	if *newTest {
		return makeTestFolder(*dir)
	}
	if !slices.Contains([]string{"", "before-send", "after-send", "during-upload", "before-store", "in-handler"}, *kill) && !slices.Contains(commitPoints, *kill) {
		return errors.New("unknown kill point")
	}
	if *ownStore && !*own {
		return errors.New("-own-store needs -own")
	}
	if slices.Contains(commitPoints, *kill) && !*buffer && !*ownStore {
		return errors.New("this kill point needs a buffer: -event-buffer or -own-store")
	}
	if *buffer && *own {
		return errors.New("-event-buffer is for test accounts only, not for an owner's own number")
	}
	if *buffer && !*unlink {
		if err := testFolder(*dir); err != nil {
			return err
		}
	}
	// An unlink needs a session. Without one, the library starts a new link.
	if *unlink {
		if _, err := os.Stat(filepath.Join(*dir, sessionFile)); err != nil {
			return errors.New("no session in this state folder: nothing to unlink")
		}
	}
	// A dry run saves a fake peer. A real run must not find it.
	if *dry {
		at, err := resolve(*dir)
		if err != nil {
			return err
		}
		if usual, err = resolve(usual); err != nil || at == usual {
			return errors.New("-dry needs its own -state folder")
		}
	}
	syscall.Umask(0o077)
	s, err := open(*dir, *own)
	if err != nil {
		return err
	}
	defer s.file.Close()
	defer s.receiver.file.Close()
	kind := "dry=" + strconv.FormatBool(*dry)
	if s.kind != "" && s.kind != kind {
		return errors.New("this state folder belongs to the other kind of run, dry or real")
	}
	if *unlink {
		// An unlink needs no -own. It keeps the folder's mode and opens no buffer.
		if s.mode != "" {
			s.own = s.mode == "own=true"
		}
		*own, *buffer, *ownStore = s.own, false, false
	} else if s.mode != "" && s.mode != "own="+strconv.FormatBool(*own) {
		// Without -own, the owner's own number would run as a test number.
		return errors.New("this state folder was used with the other -own setting")
	}
	s.killAt, s.ownStore = *kill, *ownStore
	s.ctx, s.maxDownload, s.downloadAfter, s.receiver.lose = ctx, *maxDownload, *after, *lose
	// This record marks the folder as dry or real. It is saved before the real
	// library opens. Without it, nothing connects.
	mark := fmt.Sprintf("%s own=%v kill=%s event_buffer=%v own_store=%v", kind, *own, *kill, *buffer, *ownStore)
	if err := s.write(record{Event: "run", Detail: mark}); err != nil {
		return err
	}
	if *dry {
		f := &fake{spike: s}
		if *buffer || *ownStore {
			if f.phone, err = dryPhone(ctx, s, *buffer); err != nil {
				return err
			}
			defer f.phone.Close()
		}
		s.lib = f
	} else if s.lib, err = openReal(ctx, s, *buffer); err != nil {
		return err
	}
	defer s.finishDownloads() // after the library is closed, before the files are
	if c, ok := s.lib.(io.Closer); ok {
		defer c.Close()
	}
	if *unlink {
		return s.unlink(ctx)
	}
	log.Print("results: ", filepath.Join(s.dir, resultFile))
	if err := s.run(ctx, *count, *twice, *files, *every); err != nil {
		return err
	}
	if !*dry {
		<-ctx.Done() // a real run stays connected until Ctrl-C
	}
	return nil
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx, os.Args[1:]); err != nil {
		log.Fatal(scrub(err.Error()))
	}
}
