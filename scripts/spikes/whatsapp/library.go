// What the library says and what it repeats by itself. Its log is not written: a line can hold
// ids and content. Warnings and errors are counted by their fixed format, without arguments.
package main

import (
	"encoding/json"
	"fmt"
	"log"
	"os"
	"path/filepath"

	waLog "go.mau.fi/whatsmeow/util/log"
)

const libraryFile = "library.json" // counts of warnings and errors

func (l sourceLog) Warnf(format string, _ ...any)  { l.s.countLine("warning: " + format) }
func (l sourceLog) Errorf(format string, _ ...any) { l.s.countLine("error: " + format) }
func (l sourceLog) Infof(string, ...any)           {}
func (l sourceLog) Sub(string) waLog.Logger        { return l }

// countLine counts apart, in the mode for an own number, what is written while a message of
// another chat is handled: the library handles each stanza on its own goroutine, so the mark
// of one message does not reach the next. Other lines name no chat.
func (s *spike) countLine(key string) {
	if _, other := s.others.Load(goroutine()); other {
		key = "another chat, " + key
	}
	s.logMu.Lock()
	defer s.logMu.Unlock()
	if err := tally(filepath.Join(s.dir, libraryFile), key); err != nil {
		log.Print("not counted: ", scrub(err.Error()))
	}
}

// tally adds one to each of the keys in a file of counts.
func tally(path string, keys ...string) error {
	n := map[string]int{}
	data, err := os.ReadFile(path)
	if err == nil {
		err = json.Unmarshal(data, &n)
	}
	if err != nil && !os.IsNotExist(err) {
		return err
	}
	for _, key := range keys {
		n[key]++
	}
	if data, err = json.Marshal(n); err != nil {
		return err
	}
	return replace(path, string(data))
}

// When a disconnect cuts a send, the library sends the same frame again by itself, unless it
// says that it gave up. These are its two debug lines of the pinned version.
func (s *spike) interrupted(format string, args []any) {
	switch {
	case format == "%s (%s) was interrupted by websocket disconnection (%s), waiting for reconnect to retry..." &&
		len(args) == 3 && args[1] == "message send":
		s.ofOurs("send_interrupted", fmt.Sprint(args[0]), "")
	case format == "Websocket didn't reconnect within 5 seconds of failed %s (%s)" &&
		len(args) == 2 && args[0] == "message send":
		s.ofOurs("library_gave_up", fmt.Sprint(args[1]), "")
	}
}

// ofOurs records an event of a message that this program sent, and of no other.
func (s *spike) ofOurs(event, id, detail string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.ours[id]; !ok {
		return
	}
	if err := s.write(record{Event: event, ID: id, Detail: detail, File: s.files[id]}); err != nil {
		log.Print("record failed: ", scrub(err.Error()))
	}
}
