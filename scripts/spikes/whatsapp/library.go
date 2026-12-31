// What the library says and what it repeats by itself. Its logs are not written: a line can hold
// ids and content. Warnings and errors are counted without arguments: by their fixed text, and
// for the Signal library by their place in its source.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"log"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"

	"github.com/rs/zerolog"
	signallog "go.mau.fi/libsignal/logger"
	waLog "go.mau.fi/whatsmeow/util/log"
)

const libraryFile = "library.json" // counts of warnings and errors

func (l sourceLog) Warnf(format string, _ ...any)  { l.s.countLine("warning: " + format) }
func (l sourceLog) Errorf(format string, _ ...any) { l.s.countLine("error: " + format) }
func (l sourceLog) Infof(string, ...any)           {}
func (l sourceLog) Sub(string) waLog.Logger        { return l }

// contextLog is the second logger of the library, which it takes from the context. Only the
// fixed message reaches the count: the fields, with ids and errors, are discarded.
func (s *spike) contextLog() zerolog.Logger {
	return zerolog.New(io.Discard).Level(zerolog.WarnLevel).Hook(zerolog.HookFunc(
		func(_ *zerolog.Event, level zerolog.Level, message string) {
			name := "error: "
			if level == zerolog.WarnLevel {
				name = "warning: "
			}
			s.countLine(name + message)
		}))
}

// signalLog is the logger of the Signal library, which would else write to the terminal. Its
// message holds the arguments, so it is never read.
type signalLog struct{ s *spike }

// useSignalLog sets it. The library has one logger for the whole program.
func useSignalLog(s *spike) {
	var l signallog.Loggable = signalLog{s}
	signallog.Setup(&l)
}

func (l signalLog) Warning(caller, _ string) { l.s.countLine("warning: signal " + place(caller)) }
func (l signalLog) Error(caller, _ string)   { l.s.countLine("error: signal " + place(caller)) }
func (signalLog) Debug(string, string)       {}
func (signalLog) Info(string, string)        {}
func (signalLog) Configure(string)           {}

// place is the path from the root of the Signal library, with the line. The library itself
// gives the file name only. It never returns a path of this computer.
func place(caller string) string {
	// Above this: the method of signalLog, the library's logger function, the line that wrote.
	_, path, line, ok := runtime.Caller(3)
	if _, module, found := strings.Cut(path, "/libsignal@"); ok && found {
		if _, file, found := strings.Cut(module, "/"); found {
			return file + ":" + strconv.Itoa(line)
		}
	}
	return caller
}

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
