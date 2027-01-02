package tui

import (
	"context"
	"strings"
	"testing"

	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/x/ansi"
	"synth.local/client/internal/factory"
)

const testProposalID = "11111111-2222-4333-8444-555555555555"
const otherProposalID = "11111111-2222-4333-8444-666666666666"
const testPlanHash = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
const testSetupID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"

type proposalScript struct {
	*supervisorScript
	list                                  []factory.SetupProposal
	preview                               factory.SetupProposalPreview
	previewErr, approveErr, recoveryErr   error
	approvedID, approvedHash, recoveredID string
	approvals, recoveryReads              int
	accepted                              string
}

func (r *proposalScript) SetupProposals(context.Context) ([]factory.SetupProposal, error) {
	return r.list, nil
}
func (r *proposalScript) PreviewSetupProposal(_ context.Context, row factory.SetupProposal) (factory.SetupProposalPreview, error) {
	return r.preview, r.previewErr
}
func (r *proposalScript) ApproveSetupProposal(_ context.Context, id, hash string) (string, error) {
	r.approvals++
	r.approvedID, r.approvedHash = id, hash
	return testSetupID, r.approveErr
}
func (r *proposalScript) DeclineSetupProposal(context.Context, string) error { return nil }
func (r *proposalScript) AcceptedSetup(_ context.Context, id string) (string, error) {
	r.recoveryReads++
	r.recoveredID = id
	return r.accepted, r.recoveryErr
}
func (r *proposalScript) SetupProgress(context.Context, string) (string, error) {
	return "Setup completed. Start agents separately.", nil
}

func setupProposalModel(t *testing.T) (*model, *proposalScript) {
	m, base := supervisorModel(t)
	base.observation = factory.SupervisorObservation{Status: "healthy", ActorID: 7}
	r := &proposalScript{supervisorScript: base, list: []factory.SetupProposal{{ID: testProposalID, ActorID: 7, SessionID: 8, TeamID: 9, Repository: "Example/Project"}},
		preview: factory.SetupProposalPreview{Ready: true, Hash: testPlanHash, Text: strings.Repeat("Repository Example/Project · full facts\n", 25) + "last-plan-fact"}}
	m.client = r
	m.width, m.height = 80, 9
	m.receiveSupervisor(m.openSupervisor(factory.Team{ID: 9})().(supervisorResult), epoch)
	return m, r
}

func showProposalPages(t *testing.T, m *model) {
	t.Helper()
	for i := 0; i < 100; i++ {
		view := m.view()
		if strings.Contains(view, "A approve") {
			return
		}
		m.key("pgdown", epoch)
	}
	t.Fatal("complete plan could not be reviewed")
}

func TestProposalApprovalNeedsDifferentKeyAndEveryRenderedPage(t *testing.T) {
	m, r := setupProposalModel(t)
	if !strings.Contains(m.view(), "P review proposal") {
		t.Fatal(m.view())
	}
	load := m.key("P", epoch)
	if load == nil || m.key("A", epoch) != nil {
		t.Fatal("approved while loading")
	}
	m.receiveProposal(load().(proposalResult))
	if m.key("A", epoch) != nil || r.approvals != 0 {
		t.Fatal("approved before rendering")
	}
	m.view()
	if m.key("A", epoch) != nil {
		t.Fatal("approved after only the first page")
	}
	m.key("pgdown", epoch)
	m.key("pgdown", epoch) // No intervening display: this cannot skip a page.
	showProposalPages(t, m)
	m.Update(tea.WindowSizeMsg{Width: 70, Height: 9})
	m.Update(tea.WindowSizeMsg{Width: 80, Height: 9}) // Even a resize back before View resets coverage.
	if m.key("A", epoch) != nil {
		t.Fatal("approval survived resize")
	}
	showProposalPages(t, m)
	pending := m.readSupervisor()
	if m.key("A", epoch) != nil || m.key("w", epoch) != nil {
		t.Fatal("proposal decision or attach escaped an active read")
	}
	m.receiveSupervisor(pending().(supervisorResult), epoch)
	m.key("q", epoch)
	if m.key("A", epoch) != nil {
		t.Fatal("approval escaped quit prompt")
	}
	showProposalPages(t, m)
	cmd := m.key("A", epoch)
	if cmd == nil || m.key("A", epoch) != nil {
		t.Fatal("approval unavailable or repeated in flight")
	}
	m.receiveProposal(cmd().(proposalResult))
	if r.approvals != 1 || r.approvedID != testProposalID || r.approvedHash != testPlanHash {
		t.Fatal("approval did not use the fixed plan")
	}
}

func TestProposalRefreshAndLateAnswerKeepFixedIdentity(t *testing.T) {
	m, r := setupProposalModel(t)
	old := m.key("P", epoch)
	m.key("esc", epoch)
	r.list[0].ID = otherProposalID
	m.receiveSupervisor(m.readSupervisor()().(supervisorResult), epoch)
	newRead := m.key("P", epoch)
	m.receiveProposal(old().(proposalResult))
	if m.key("A", epoch) != nil || !strings.Contains(m.view(), "Reading") {
		t.Fatal("old preview affected new view")
	}
	m.receiveProposal(newRead().(proposalResult))
	r.list[0].ID = testProposalID
	m.receiveSupervisor(m.readSupervisor()().(supervisorResult), epoch)
	showProposalPages(t, m)
	m.receiveProposal(m.key("A", epoch)().(proposalResult))
	if r.approvedID != otherProposalID || r.approvedHash != testPlanHash {
		t.Fatal("refresh changed the open plan")
	}
}

func TestProposalUnclearAnswerReadsAcceptedIDWithoutRepeat(t *testing.T) {
	m, r := setupProposalModel(t)
	r.approveErr = factory.ErrUnavailable
	r.recoveryErr = factory.ErrUnavailable
	r.accepted = testSetupID
	m.receiveProposal(m.key("P", epoch)().(proposalResult))
	showProposalPages(t, m)
	recover := m.receiveProposal(m.key("A", epoch)().(proposalResult))
	if recover == nil || m.key("A", epoch) != nil {
		t.Fatal("did not read accepted ID")
	}
	m.receiveProposal(recover().(proposalResult))
	if m.key("A", epoch) != nil || !strings.Contains(m.view(), "Approval outcome unclear") {
		t.Fatal("uncertain approval was rearmed")
	}
	r.recoveryErr = nil
	m.receiveProposal(m.key("r", epoch)().(proposalResult))
	if r.recoveryReads != 2 || r.recoveredID != testProposalID || r.approvals != 1 {
		t.Fatal("wrong recovery")
	}
	m.key("esc", epoch)
	m.receiveProposal(m.key("P", epoch)().(proposalResult))
	if m.key("A", epoch) != nil || r.approvals != 1 {
		t.Fatal("reopened proposal repeated approval")
	}
}

func TestProposalEscapingAndExpiredRefusedStates(t *testing.T) {
	m, r := setupProposalModel(t)
	r.preview.Text = "Full plan \x1b]52;c;private\a\u202e" + strings.Repeat("界x", 70) + "last-fact"
	m.receiveProposal(m.key("P", epoch)().(proposalResult))
	for i := 0; i < 30; i++ {
		view := m.view()
		if strings.ContainsAny(view, "\x1b\u202e\a") || strings.Contains(view, "private") {
			t.Fatal("untrusted terminal controls")
		}
		for _, line := range strings.Split(view, "\n") {
			if ansi.StringWidth(line) > m.width {
				t.Fatal("overflowed rendered page")
			}
		}
		if strings.Contains(view, "A approve") {
			break
		}
		m.key("pgdown", epoch)
	}
	m.key("esc", epoch)
	for _, tc := range []struct {
		status int
		want   string
	}{{404, "expired"}, {403, "refused"}} {
		r.previewErr = &factory.HTTPError{Status: tc.status}
		m.receiveProposal(m.key("P", epoch)().(proposalResult))
		if !strings.Contains(strings.ToLower(m.view()), tc.want) || m.key("A", epoch) != nil {
			t.Fatal(m.view())
		}
		m.key("esc", epoch)
	}
	m.supervisor.prompt = "restart"
	if m.key("P", epoch) != nil || m.supervisor.proposal != nil {
		t.Fatal("proposal escaped restart prompt")
	}
}
