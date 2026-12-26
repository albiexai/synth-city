// Package logx writes the connector's log. A line holds a fixed event name and
// safe fields. Only this package can make either of them, so no message text, id
// or token gets into the log.
package logx

import (
	"fmt"
	"io"
	"strconv"
	"strings"
	"sync"
	"time"
)

// Event is a fixed name.
type Event struct{ name string }

// The events. A later part adds its own here.
var (
	Started        = Event{"started"}
	Stopped        = Event{"stopped"}
	libraryWarning = Event{"library_warning"}
	libraryError   = Event{"library_error"}
	NotLinked      = Event{"not_linked_run_setup"}
)

// Link is the event for a state of the WhatsApp link. It takes the fixed codes
// of hello only.
func Link(state string) Event {
	switch state {
	case "connecting", "connected", "disconnected", "logged_out", "banned", "replaced", "outdated":
		return Event{"link_" + state}
	}
	return Event{"link_unknown"}
}

// Field is one safe value.
type Field struct{ key, value string }

// Status is an HTTP status code.
func Status(code int) Field { return Field{"status", strconv.Itoa(code)} }

// Count is a number of things.
func Count(n int) Field { return Field{"count", strconv.Itoa(n)} }

// Elapsed is a duration.
func Elapsed(d time.Duration) Field { return Field{"elapsed", d.String()} }

// ErrorType names the Go type of an error. The text of an error can quote a
// message, so there is no field for it.
func ErrorType(err error) Field { return Field{"error_type", fmt.Sprintf("%T", err)} }

// Log writes one line for each event. It is safe for concurrent use.
type Log struct {
	mu  sync.Mutex
	out io.Writer
}

// New writes to out.
func New(out io.Writer) *Log { return &Log{out: out} }

// Write writes one event.
func (l *Log) Write(event Event, fields ...Field) {
	var line strings.Builder
	line.WriteString("event=" + event.name)
	for _, field := range fields {
		line.WriteString(" " + field.key + "=" + field.value)
	}
	line.WriteByte('\n')
	l.mu.Lock()
	defer l.mu.Unlock()
	io.WriteString(l.out, line.String())
}

// Library is the logger for the WhatsApp library. It keeps that the library
// warned or failed, and drops the message and its arguments, which can hold
// message content. It drops information and debug lines entirely.
type Library struct{ log *Log }

// Library returns the logger for the library.
func (l *Log) Library() Library { return Library{l} }

// Errorf notes an error of the library.
func (l Library) Errorf(string, ...any) { l.log.Write(libraryError) }

// Warnf notes a warning of the library.
func (l Library) Warnf(string, ...any) { l.log.Write(libraryWarning) }

// Infof drops the line.
func (Library) Infof(string, ...any) {}

// Debugf drops the line.
func (Library) Debugf(string, ...any) {}
