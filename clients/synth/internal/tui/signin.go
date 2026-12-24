package tui

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"

	"synth.local/client/internal/factory"
)

// The sign-in panel follows the Android device sign-in: a code, a fixed GitHub
// address, polling at the controller's pace, a check of the factory, then the
// header shows who is signed in. The session never leaves the factory package:
// this file only passes factory.NewSession from one call to the next.

// signer is the part of the client that signs in. A client without it has no
// sign-in keys.
type signer interface {
	SignInOptions(context.Context) (factory.SignInOptions, error)
	StartDevice(context.Context, factory.SignInOptions) (factory.Challenge, error)
	PollSignIn(context.Context, factory.Challenge, time.Duration) (factory.PollOutcome, error)
	FinishSignIn(context.Context, string, factory.NewSession) (factory.Identity, error)
	SignOut(context.Context) error
	Identity(context.Context) (factory.Identity, bool, error)
	DiscardSession(context.Context, factory.NewSession)
	SignInNeeded() bool
}

// tokenNoticer is the part of the client that knows whether the operator token is ignored.
type tokenNoticer interface {
	OperatorTokenIgnored(context.Context) bool
}

type tokenIgnored bool

const tokenIgnoredText = "SYNTH_CITY_OPERATOR_TOKEN is ignored: this controller uses sign-in."

// checkToken asks once at start. The notice itself is shown once per run.
func (m *model) checkToken() tea.Cmd {
	if m.tokenNotice == nil {
		return nil
	}
	client, ctx := m.tokenNotice, m.ctx
	return func() tea.Msg { return tokenIgnored(client.OperatorTokenIgnored(ctx)) }
}

const (
	signInNeededText = "Sign in needed · press I to sign in"
	signInFailed     = "Could not sign in. Please try again."
)

// The panel offers GitHub only. A local code is typed at the command line.
var errLocalOnly = errors.New("Only a local code works here. Run synth sign in in a shell, with this factory's --server.")

type signInPanel struct {
	phase     string // starting, code, confirming or failed
	challenge factory.Challenge
	instance  string // the factory that offered the sign-in
	interval  time.Duration
	wait      time.Duration // the pause before the next poll
	expiresAt time.Time
	reason    string
	ctx       context.Context
	cancel    context.CancelFunc
}

type (
	signInStarted struct {
		panel     *signInPanel
		instance  string
		challenge factory.Challenge
		err       error
	}
	signInTick   struct{ panel *signInPanel }
	signInPolled struct {
		panel *signInPanel
		out   factory.PollOutcome
		err   error
	}
	signInFinished struct {
		panel    *signInPanel
		identity factory.Identity
		err      error
	}
	signedOut struct{ err error }
	account   struct {
		identity factory.Identity
		ok       bool
	}
)

func accountLabel(id factory.Identity) string { return plain(id.Name) + " (" + plain(id.Role) + ")" }

func (m *model) closeSignIn() {
	if p := m.signIn; p != nil && p.cancel != nil {
		p.cancel()
	}
	m.signIn = nil
}

func (m *model) openSignIn(now time.Time) tea.Cmd {
	if m.signer == nil {
		m.notice("Sign-in is not available", now)
		return nil
	}
	m.closeSignIn()
	ctx, cancel := context.WithCancel(m.ctx)
	p := &signInPanel{phase: "starting", ctx: ctx, cancel: cancel}
	m.signIn = p
	client := m.signer
	return func() tea.Msg {
		o, err := client.SignInOptions(ctx)
		var ch factory.Challenge
		switch {
		case err == nil && o.Device:
			ch, err = client.StartDevice(ctx, o)
		case err == nil:
			err = errLocalOnly
		}
		return signInStarted{p, o.Instance, ch, err}
	}
}

// signInKey handles keys while the panel is open. Esc ends it, and so does q.
func (m *model) signInKey(key string, now time.Time) tea.Cmd {
	switch key {
	case "esc":
		m.closeSignIn()
	case "I":
		if m.signIn.phase == "failed" {
			return m.openSignIn(now)
		}
	}
	return nil
}

func (m *model) afterSignIn(p *signInPanel, wait time.Duration) tea.Cmd {
	p.wait = wait
	return tea.Tick(wait, func(time.Time) tea.Msg { return signInTick{p} })
}

func (m *model) failSignIn(p *signInPanel, reason string) {
	p.cancel()
	p.phase, p.reason = "failed", reason
}

func (m *model) receiveSignInStarted(msg signInStarted, now time.Time) tea.Cmd {
	p := msg.panel
	if p != m.signIn {
		return nil
	}
	if msg.err != nil {
		m.failSignIn(p, signInReason(msg.err))
		return nil
	}
	p.phase, p.instance, p.challenge, p.interval = "code", msg.instance, msg.challenge, msg.challenge.Interval
	p.expiresAt = now.Add(msg.challenge.ExpiresIn)
	return m.afterSignIn(p, p.interval)
}

func (m *model) receiveSignInTick(msg signInTick, now time.Time) tea.Cmd {
	p := msg.panel
	if p != m.signIn || p.phase != "code" {
		return nil
	}
	if !now.Before(p.expiresAt) {
		m.failSignIn(p, "The code expired. Sign in again for a new code.")
		return nil
	}
	ctx, client, ch, interval := p.ctx, m.signer, p.challenge, p.interval
	return func() tea.Msg {
		out, err := client.PollSignIn(ctx, ch, interval)
		return signInPolled{p, out, err}
	}
}

func (m *model) receiveSignInPolled(msg signInPolled, now time.Time) tea.Cmd {
	p := msg.panel
	if p != m.signIn || p.phase != "code" {
		if msg.err == nil && msg.out.Kind == factory.PollApproved { // Esc came first
			client, ctx, session := m.signer, m.ctx, msg.out.Session
			return func() tea.Msg { client.DiscardSession(ctx, session); return nil }
		}
		return nil
	}
	switch {
	case msg.err != nil:
		return nil // only a cancelled context reaches here, and the panel is closed
	case msg.out.Kind == factory.PollStopped:
		m.failSignIn(p, msg.out.Reason)
	case msg.out.Kind == factory.PollApproved:
		p.phase = "confirming"
		ctx, client, instance, session := p.ctx, m.signer, p.instance, msg.out.Session
		return func() tea.Msg {
			id, err := client.FinishSignIn(ctx, instance, session)
			return signInFinished{p, id, err}
		}
	default:
		p.interval = msg.out.Interval
		if !now.Before(p.expiresAt) {
			m.failSignIn(p, "The code expired. Sign in again for a new code.")
			return nil
		}
		return m.afterSignIn(p, msg.out.Wait)
	}
	return nil
}

func (m *model) receiveSignInFinished(msg signInFinished, now time.Time) tea.Cmd {
	p := msg.panel
	if p != m.signIn {
		if msg.err == nil { // the session was saved before Esc took effect
			m.account = accountLabel(msg.identity)
		}
		return nil
	}
	if msg.err != nil {
		reason := signInFailed
		if errors.Is(msg.err, factory.ErrWrongFactory) {
			reason = msg.err.Error()
		}
		m.failSignIn(p, reason)
		return nil
	}
	m.closeSignIn()
	m.account = accountLabel(msg.identity)
	m.notice("Signed in as "+m.account, now)
	return m.refresh()
}

func (m *model) signOut(now time.Time) tea.Cmd {
	if m.signer == nil {
		m.notice("Sign-in is not available", now)
		return nil
	}
	client, ctx := m.signer, m.ctx
	return func() tea.Msg { return signedOut{client.SignOut(ctx)} }
}

func (m *model) receiveSignedOut(msg signedOut, now time.Time) tea.Cmd {
	m.account = ""
	text := "Signed out"
	if msg.err != nil {
		text = "Signed out here · the controller did not confirm"
	}
	m.notice(text, now)
	return m.refresh()
}

// readAccount reads who the stored session belongs to. It sends nothing without one.
func (m *model) readAccount() tea.Cmd {
	if m.signer == nil {
		return nil
	}
	client, ctx := m.signer, m.ctx
	return func() tea.Msg {
		id, ok, _ := client.Identity(ctx)
		return account{id, ok}
	}
}

// signInReason words a failure to start. Nothing from the controller's body is shown.
func signInReason(err error) string {
	var he *factory.HTTPError
	switch {
	case errors.Is(err, factory.ErrSignInOff), errors.Is(err, factory.ErrNoSignInWay), errors.Is(err, errLocalOnly):
		return err.Error()
	case errors.Is(err, factory.ErrUnavailable):
		return "Cannot reach the controller."
	case errors.Is(err, factory.ErrSchema):
		return "The controller sent an unexpected reply. Check the controller version."
	case errors.As(err, &he) && he.Code == "too_many_signin_attempts":
		return "Too many sign-in attempts. Try again later."
	}
	return signInFailed
}

// refusal words a 401 or 403 for a screen that reads with the user's session.
// Any other error is "".
func refusal(err error) string {
	var he *factory.HTTPError
	switch {
	case errors.Is(err, factory.ErrSignInNeeded), errors.As(err, &he) && he.Status == http.StatusUnauthorized:
		return signInNeededText
	case errors.As(err, &he) && he.Status == http.StatusForbidden && he.Code == "not_team_director":
		return "Read only: you do not direct this team"
	case errors.As(err, &he) && he.Status == http.StatusForbidden:
		return "Not allowed · You don’t have permission to view this information."
	}
	return ""
}

func timeLeft(d time.Duration) string {
	switch {
	case d <= 0:
		return "now"
	case d < 90*time.Second:
		return fmt.Sprintf("%d s", int(d.Seconds()))
	}
	return fmt.Sprintf("%d min", int((d+30*time.Second)/time.Minute))
}

func renderSignIn(s screen, p ink) string {
	w, h := s.Width, s.Height
	l := s.signIn
	title := "Sign in"
	if s.Host != "" {
		title += " · " + plain(s.Host)
	}
	lines := []string{screenTitle(p, title, w)}
	note := func(style lipgloss.Style, text string) {
		lines = append(lines, wrapText(p, "", text, w, style)...)
	}
	hints := "Esc cancel"
	switch l.phase {
	case "starting":
		note(quiet, "Contacting the controller…")
	case "code":
		note(heading, "1. Open "+factory.DevicePage)
		note(heading, "2. Enter the code "+plain(l.challenge.Code))
		note(quiet, "Waiting for approval · expires in "+timeLeft(l.expiresAt.Sub(s.Now)))
	case "confirming":
		note(quiet, "Checking factory…")
	default:
		note(danger, l.reason)
		hints = "I try again  Esc close"
	}
	for len(lines) < h-1 {
		lines = append(lines, "")
	}
	return strings.Join(append(lines[:min(h-1, len(lines))], commandBar(p, hints, w)), "\n")
}
