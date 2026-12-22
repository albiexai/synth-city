package tui

import (
	"context"
	"errors"
	"strings"
	"synth.local/client/internal/factory"
	"testing"
	"time"
)

type inboxScript struct {
	script
	data factory.Inbox
	team int64
	err  error
}

func (c *inboxScript) Inbox(ctx context.Context, team int64) (factory.Inbox, error) {
	c.lastCtx, c.team = ctx, team
	return c.data, c.err
}
func TestInboxRefreshAndReturn(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	c := &inboxScript{}
	work := factory.InboxRow{TeamID: 42, WorkID: 73, IssueNumber: 7, Title: "Review pull request", Key: "work"}
	slot := factory.InboxRow{TeamID: 42, SlotID: 2, Title: "Waiting for input", Detail: "Sign-in", Key: "slot"}
	c.data.Rows = []factory.InboxRow{work, slot}
	m := newModel(t.Context(), c, factory.Query{Team: 42}, 0, time.Second)
	m.width, m.height = 61, 12
	defer m.key("ctrl+c", epoch)
	cmd := m.key("n", epoch)
	m.receiveInbox(cmd().(inboxResult), epoch)
	if c.team != 42 || !strings.Contains(render(m.screen(epoch)), "GH#7") {
		t.Fatal("missing scoped issue")
	}
	msg := m.key("enter", epoch)().(result)
	if msg.resource != item || c.ids[0] != 73 || m.screen(epoch).inbox != nil {
		t.Fatal("did not load exact work ID")
	}
	m.key("esc", epoch)
	m.key("down", epoch)
	c.data.Rows = []factory.InboxRow{slot, work}
	m.receiveInbox(m.key("r", epoch)().(inboxResult), epoch)
	if m.inbox.row != 0 || !strings.Contains(render(m.screen(epoch)), "Sign-in") {
		t.Fatal("refresh changed selection")
	}
	m.receiveAgents(m.key("enter", epoch)().(agentResult))
	if c.panesTeam != 42 || m.agents.preferredSlot != 2 {
		t.Fatal("did not open team agent list")
	}
	m.key("esc", epoch)
	if m.screen(epoch).inbox == nil {
		t.Fatal("lost inbox on return")
	}
	c.err = errors.New("offline")
	m.receiveInbox(m.key("r", epoch)().(inboxResult), epoch)
	if s := render(m.screen(epoch)); !strings.Contains(s, "Showing last read") || !strings.Contains(s, "Sign-in") {
		t.Fatalf("lost last result: %s", s)
	}
	old := m.key("r", epoch)().(inboxResult)
	m.key("esc", epoch)
	m.receiveInbox(old, epoch)
	if m.inbox != nil {
		t.Fatal("late response reopened closed inbox")
	}
}
func TestIncompleteInboxDoesNotClaimAllClear(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	s := screen{Width: 46, Height: 10, inbox: &inboxPanel{lastGood: epoch, Inbox: factory.Inbox{Warnings: []string{"Team #9: coverage unknown"}}}}
	text := render(s)
	if strings.Contains(text, "Nothing needs you") || !strings.Contains(text, "Partial") || !strings.Contains(text, "available observations") {
		t.Fatal(text)
	}
	s.inbox.Warnings = nil
	if !strings.Contains(render(s), "Nothing needs you") {
		t.Fatal("missing complete empty state")
	}
}
