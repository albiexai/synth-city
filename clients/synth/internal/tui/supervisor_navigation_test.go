package tui

import (
	"context"
	"errors"
	"strings"
	"synth.local/client/internal/factory"
	"testing"
	"time"
)

type navigationReader struct {
	script
	supervisionTeam int64
}

func (r *navigationReader) Supervisor(ctx context.Context, id int64) (factory.SupervisorObservation, error) {
	r.supervisionTeam = id
	r.lastCtx = ctx
	return factory.SupervisorObservation{Status: "none", GraceSeconds: 60}, nil
}
func TestSupervisorNavigationScopesAndReturns(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	for _, all := range []bool{false, true} {
		c := &navigationReader{}
		id := int64(42)
		if all {
			id = 0
		}
		m := newModel(t.Context(), c, factory.Query{Team: id, Category: "active", Cursor: "same-page"}, 0, time.Second)
		m.width, m.height = 80, 18
		sendPage(m, epoch, row(18, "active"), row(21, "active"))
		m.key("down", epoch)
		cmd := m.key("S", epoch)
		want := int64(42)
		if all {
			c.teams = []factory.Team{{ID: 6, Name: "Alpha"}, {ID: 8, Name: "Beta"}}
			m.receiveTeams(cmd().(teamResult))
			if v := m.view(); strings.Contains(v, "All teams") || !strings.Contains(v, "Choose a team") {
				t.Fatal(v)
			}
			m.key("down", epoch)
			cmd = m.key("enter", epoch)
			want = 8
		}
		m.Update(cmd())
		if c.supervisionTeam != want || m.supervisor == nil {
			t.Fatalf("opened team %d, want %d", c.supervisionTeam, want)
		}
		m.key("esc", epoch)
		if m.supervisor != nil || m.picker != nil || m.query.Team != id || m.query.Category != "active" || m.query.Cursor != "same-page" || m.selected.work.ID != 21 {
			t.Fatal("lost board scope or row")
		}
		m.key("ctrl+c", epoch)
	}
}
func TestSupervisorTeamChoiceDoesNotObserveWithoutSelection(t *testing.T) {
	m, _ := testModel(t, 0)
	m.query.Team = 0
	for _, err := range []error{nil, errors.New("unavailable")} {
		msg := m.key("S", epoch)().(teamResult)
		msg.err = err
		m.receiveTeams(msg)
		if m.key("enter", epoch) != nil || m.supervisor != nil {
			t.Fatal("opened Supervisor without a selected team")
		}
		m.key("esc", epoch)
	}
}
func TestOverdueSupervisorInboxRoute(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	m, _ := testModel(t, 0)
	m.width, m.height = 68, 14
	p := &inboxPanel{row: 1, Inbox: factory.Inbox{Rows: []factory.InboxRow{{WorkID: 5}, {Supervisor: true, TeamID: 9, Team: "Ops", Title: "Supervisor check-in overdue"}}}}
	m.inbox = p
	if !strings.Contains(m.view(), "Enter Supervisor") {
		t.Fatal("overdue row has no drill-down")
	}
	m.Update(m.key("enter", epoch)())
	if m.supervisor == nil || m.panes.open[paneDetails] {
		t.Fatal("opened wrong target")
	}
	m.key("esc", epoch)
	if m.inbox != p || m.inbox.row != 1 {
		t.Fatal("lost inbox cursor")
	}
}
