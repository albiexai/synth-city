package tui

import (
	"context"
	"io"
	"strings"
	"testing"
	"time"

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
	list                                            []factory.SetupProposal
	preview                                         factory.SetupProposalPreview
	previewErr, approveErr, declineErr, recoveryErr error
	approvedID, approvedHash, recoveredID           string
	approvals, declines, recoveryReads              int
	accepted                                        string
	progress                                        factory.SetupProgress
	progressReads                                   int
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
func (r *proposalScript) DeclineSetupProposal(context.Context, string) error {
	r.declines++
	return r.declineErr
}
func (r *proposalScript) AcceptedSetup(_ context.Context, id string) (string, error) {
	r.recoveryReads++
	r.recoveredID = id
	return r.accepted, r.recoveryErr
}
func (r *proposalScript) SetupProgress(context.Context, string) (factory.SetupProgress, error) {
	r.progressReads++
	return r.progress, nil
}

func setupProposalModel(t *testing.T) (*model, *proposalScript) {
	m, base := supervisorModel(t)
	base.observation = factory.SupervisorObservation{Status: "healthy", ActorID: 7}
	r := &proposalScript{supervisorScript: base, list: []factory.SetupProposal{{ID: testProposalID, ActorID: 7, SessionID: 8, TeamID: 9, Repository: "Example/Project"}},
		preview:  factory.SetupProposalPreview{Ready: true, Hash: testPlanHash, Summary: "Setup summary: Example/Project", Text: strings.Repeat("Repository Example/Project · full facts\n", 25) + "last-plan-fact"},
		progress: factory.SetupProgress{Hash: testPlanHash, Status: "completed", Steps: 6, Text: "Setup completed. Start members on Teams. Teams → Autonomy."}}
	m.client = r
	m.proposalOutput = &proposalOutput{Writer: io.Discard}
	m.width, m.height = 80, 9
	m.receiveSupervisor(m.openSupervisor(factory.Team{ID: 9})().(supervisorResult), epoch)
	return m, r
}

type incompleteOutput struct {
	n   int
	err error
}

func (o incompleteOutput) Write([]byte) (int, error) { return o.n, o.err }

func drawProposal(m *model) string {
	v := m.View()
	m.proposalOutput.Write([]byte(ansi.SetWindowTitle(v.WindowTitle)))
	return v.Content
}

func showProposalPages(t *testing.T, m *model) {
	t.Helper()
	for i := 0; i < 100; i++ {
		view := drawProposal(m)
		if strings.Contains(view, "A approve") {
			return
		}
		m.key("pgdown", epoch)
	}
	t.Fatal("complete plan could not be reviewed")
}

func TestProposalApprovalNeedsDifferentKeyAndEveryRenderedPage(t *testing.T) {
	m, r := setupProposalModel(t)
	r.preview.Summary += strings.Repeat("\nSummary detail", 8)
	load := m.key("P", epoch)
	if load == nil || m.key("A", epoch) != nil {
		t.Fatal("approved while loading")
	}
	m.receiveProposal(load().(proposalResult))
	first := m.View().Content
	if !strings.Contains(first, testProposalID) || !strings.Contains(first, testPlanHash) || !strings.Contains(first, "Setup summary") || strings.Contains(first, "full facts") || m.key("A", epoch) != nil {
		t.Fatal("summary page did not preserve the full review gate")
	}
	marker := []byte(ansi.SetWindowTitle(m.View().WindowTitle))
	for _, writer := range []incompleteOutput{{0, nil}, {len(marker) - 1, nil}, {len(marker), io.ErrShortWrite}} {
		m.proposalOutput.Writer = writer
		m.proposalOutput.Write(marker)
		m.key("pgdown", epoch)
		if m.supervisor.proposal.page != 0 || m.key("A", epoch) != nil {
			t.Fatal("incomplete frame authorized navigation")
		}
	}
	m.proposalOutput.Writer = io.Discard
	showProposalPages(t, m)
	stale := m.View()
	m.Update(tea.WindowSizeMsg{Width: 70, Height: 9})
	m.Update(tea.WindowSizeMsg{Width: 80, Height: 9}) // Even a resize back before View resets coverage.
	m.View()
	m.proposalOutput.Write([]byte(ansi.SetWindowTitle(stale.WindowTitle)))
	m.key("pgdown", epoch)
	if m.key("A", epoch) != nil || m.supervisor.proposal.page != 0 {
		t.Fatal("stale frame survived resize")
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

func TestProposalDecisionReadsAcceptedIDWithoutRepeat(t *testing.T) {
	t.Run("confirmed decline", func(t *testing.T) {
		m, r := setupProposalModel(t)
		r.recoveryErr = &factory.HTTPError{Status: 404}
		m.receiveProposal(m.key("P", epoch)().(proposalResult))
		m.receiveProposal(m.key("D", epoch)().(proposalResult))
		if read := m.key("r", epoch); read != nil {
			m.receiveProposal(read().(proposalResult))
		}
		if !strings.Contains(m.view(), "Proposal declined.") || strings.Contains(m.view(), "r read again") || r.recoveryReads != 0 {
			t.Fatal("confirmed decline changed or offered a result read")
		}
		m.key("esc", epoch)
		if read := m.key("P", epoch); read != nil {
			m.receiveProposal(read().(proposalResult))
		}
		if !strings.Contains(m.view(), "Proposal declined.") || strings.Contains(m.view(), "r read again") || m.key("r", epoch) != nil || m.key("A", epoch) != nil || m.key("D", epoch) != nil || r.declines != 1 || r.approvals != 0 || r.recoveryReads != 0 {
			t.Fatal("reopened decline did not retain the confirmed result")
		}
	})

	for _, key := range []string{"A", "D"} {
		t.Run(key, func(t *testing.T) {
			m, r := setupProposalModel(t)
			r.approveErr, r.declineErr = factory.ErrUnavailable, factory.ErrUnavailable
			r.recoveryErr = &factory.HTTPError{Status: 404}
			m.receiveProposal(m.key("P", epoch)().(proposalResult))
			showProposalPages(t, m)
			decision := m.key(key, epoch)
			m.key("esc", epoch)
			if m.supervisor.proposal == nil || m.key("A", epoch) != nil || m.key("D", epoch) != nil {
				t.Fatal("in-flight decision could close or repeat")
			}
			read := m.receiveProposal(decision().(proposalResult))
			m.receiveProposal(read().(proposalResult))
			if !strings.Contains(m.view(), "Decision outcome unclear") || m.key("A", epoch) != nil || m.key("D", epoch) != nil {
				t.Fatal("uncertain decision was rearmed")
			}
			if key == "A" {
				r.recoveryErr, r.accepted = nil, testSetupID
				progress := m.receiveProposal(m.key("r", epoch)().(proposalResult))
				if m.supervisor.proposal.setupID != testSetupID || progress == nil {
					t.Fatal("lost accepted ID or progress read")
				}
				m.receiveProposal(progress().(proposalResult))
				reads := r.recoveryReads
				m.receiveProposal(m.key("r", epoch)().(proposalResult))
				if !strings.Contains(m.view(), "Setup completed.") || r.recoveryReads != reads {
					t.Fatal("accepted setup did not refresh its progress")
				}
			}
			reads := r.recoveryReads
			m.key("esc", epoch)
			progress := m.receiveProposal(m.key("P", epoch)().(proposalResult))
			if m.key("A", epoch) != nil || m.key("D", epoch) != nil || r.approvals+r.declines != 1 || reads == 0 || r.recoveryReads != reads+1 || r.recoveredID != testProposalID {
				t.Fatal("reopened proposal repeated decision or lost its identity")
			}
			if key == "A" {
				r.progress.Hash = strings.Repeat("b", 64)
				m.receiveProposal(progress().(proposalResult))
				if !strings.Contains(m.view(), "Cannot read setup progress") || strings.Contains(m.view(), "Setup completed") {
					t.Fatal("reopened acceptance lost its approved hash")
				}
			}
		})
	}
}

func TestProposalRendererDisplaysEveryPageBeforeApproval(t *testing.T) {
	m, r := setupProposalModel(t)
	r.preview.Text = strings.Repeat("first-fact\n", 6) + strings.Repeat("second-fact\n", 7) + "FINAL-UNIQUE"
	m.frozen = true
	m.receiveProposal(m.key("P", epoch)().(proposalResult))
	screen := &output{}
	m.proposalOutput = &proposalOutput{Writer: screen}
	program := tea.NewProgram(m, tea.WithInput(nil), tea.WithOutput(m.proposalOutput), tea.WithWindowSize(80, 9), tea.WithFPS(5), tea.WithContext(t.Context()))
	done := make(chan error, 1)
	go func() { _, err := program.Run(); done <- err }()
	t.Cleanup(program.Kill)
	screen.waitFor(t, "Setup summary")
	time.Sleep(20 * time.Millisecond)
	program.Send(tea.KeyPressMsg{Code: tea.KeyPgDown})
	screen.waitFor(t, "first-fact")
	time.Sleep(20 * time.Millisecond)
	for range 3 {
		program.Send(tea.KeyPressMsg{Code: tea.KeyPgDown})
	}
	program.Send(tea.KeyPressMsg{Code: 'A', Text: "A"})
	screen.waitFor(t, "second-fact")
	time.Sleep(250 * time.Millisecond)
	screen.mu.Lock()
	premature := strings.Contains(screen.b.String(), "A approve") || strings.Contains(screen.b.String(), "Setup accepted")
	screen.mu.Unlock()
	if premature {
		t.Fatal("burst skipped page or approved")
	}
	program.Send(tea.KeyPressMsg{Code: tea.KeyPgDown})
	screen.waitFor(t, "FINAL-UNIQUE")
	screen.waitFor(t, "A approve")
	time.Sleep(20 * time.Millisecond)
	program.Send(tea.KeyPressMsg{Code: 'A', Text: "A"})
	screen.waitFor(t, "Setup accepted")
	program.Quit()
	if err := <-done; err != nil || r.approvals != 1 {
		t.Fatalf("ordinary paging: %v, %d approvals", err, r.approvals)
	}
}

func TestProposalEscapingAndExpiredRefusedStates(t *testing.T) {
	m, r := setupProposalModel(t)
	r.preview.Text = "Full plan \x1b]52;c;private\a\u202e" + strings.Repeat("界x", 70) + "last-fact\n\"future_field\": 9007199254740997"
	m.receiveProposal(m.key("P", epoch)().(proposalResult))
	m.Update(tea.WindowSizeMsg{Width: 80, Height: 20})
	drawProposal(m)
	m.key("pgdown", epoch)
	view := drawProposal(m)
	if strings.ContainsAny(view, "\x1b\u202e\a") || strings.Contains(view, "private") || !strings.Contains(view, "last-fact") || !strings.Contains(view, `"future_field": 9007199254740997`) {
		t.Fatal("untrusted terminal controls or truncated facts")
	}
	for _, line := range strings.Split(view, "\n") {
		if ansi.StringWidth(line) > m.width {
			t.Fatal("overflowed rendered page")
		}
	}
	m.key("esc", epoch)
	for status, want := range map[int]string{404: "expired", 403: "refused"} {
		r.previewErr = &factory.HTTPError{Status: status}
		m.receiveProposal(m.key("P", epoch)().(proposalResult))
		if !strings.Contains(strings.ToLower(m.view()), want) || m.key("A", epoch) != nil {
			t.Fatal(m.view())
		}
		m.key("esc", epoch)
	}
	m.supervisor.prompt = "restart"
	if m.key("P", epoch) != nil || m.supervisor.proposal != nil {
		t.Fatal("proposal escaped restart prompt")
	}
}

func TestProposalProgressPollsUntilTerminalWithoutRepeatingDecision(t *testing.T) {
	for _, status := range []string{"completed", "failed", "interrupted"} {
		t.Run(status, func(t *testing.T) {
			m, r := setupProposalModel(t)
			m.frozen = true
			m.supervisor.due = time.Time{}
			r.progress = factory.SetupProgress{Hash: testPlanHash, Status: "running", Steps: 2, Text: "Setup running\nApproval recorded\nRepository prepared"}
			m.receiveProposal(m.key("P", epoch)().(proposalResult))
			showProposalPages(t, m)
			read := m.receiveProposal(m.key("A", epoch)().(proposalResult))
			m.receiveProposal(read().(proposalResult))
			p := m.supervisor.proposal
			if p.due.IsZero() || r.progressReads != 1 || r.approvals != 1 || !strings.Contains(m.view(), "Repository prepared") {
				t.Fatal("running progress did not schedule a read")
			}
			p.due = time.Now().Add(-time.Second)
			m.schedule(time.Now())
			if m.wakeAt != p.due {
				t.Fatal("scheduler does not include accepted setup deadline")
			}
			r.progress = factory.SetupProgress{Hash: testPlanHash, Status: status, Steps: 2, Text: "Setup " + status}
			if status == "completed" {
				r.progress.Steps = 6
			}
			_, cmd := m.Update(m.wakeTicket)
			if cmd == nil || p.busy != "progress" || m.key("r", epoch) != nil || m.key("A", epoch) != nil {
				t.Fatal("scheduled read missing or repeated")
			}
			m.receiveProposal(cmd().(proposalResult))
			if !p.due.IsZero() || r.progressReads != 2 || r.approvals != 1 || !strings.Contains(m.view(), "Setup "+status) {
				t.Fatal("terminal result did not stop polling")
			}
		})
	}
	t.Run("wrong hash and closure", func(t *testing.T) {
		m, r := setupProposalModel(t)
		m.frozen = true
		m.supervisor.due = time.Time{}
		r.progress = factory.SetupProgress{Hash: strings.Repeat("b", 64), Status: "completed", Steps: 6, Text: "Setup completed"}
		m.receiveProposal(m.key("P", epoch)().(proposalResult))
		showProposalPages(t, m)
		read := m.receiveProposal(m.key("A", epoch)().(proposalResult))
		m.receiveProposal(read().(proposalResult))
		p := m.supervisor.proposal
		if !p.due.IsZero() || strings.Contains(m.view(), "Setup completed") || !strings.Contains(m.view(), "Cannot read setup progress") {
			t.Fatal("mismatched hash was treated as completion")
		}
		r.progress = factory.SetupProgress{Hash: testPlanHash, Status: "running", Steps: 2, Text: "Setup running\nRepository prepared"}
		m.receiveProposal(m.key("r", epoch)().(proposalResult))
		r.progress.Steps, r.progress.Text = 1, "Setup running"
		m.receiveProposal(m.key("r", epoch)().(proposalResult))
		if !p.due.IsZero() || !strings.Contains(m.view(), "Last confirmed progress") || !strings.Contains(m.view(), "Repository prepared") {
			t.Fatal("regressing progress replaced confirmed steps")
		}
		r.progress.Steps, r.progress.Text = 3, "Setup running\nTeam created"
		m.receiveProposal(m.key("r", epoch)().(proposalResult))
		p.due = time.Now().Add(-time.Second)
		m.schedule(time.Now())
		_, cmd := m.Update(m.wakeTicket)
		m.key("esc", epoch)
		m.receiveProposal(cmd().(proposalResult))
		m.schedule(time.Now())
		if m.supervisor.proposal != nil || !m.wakeAt.IsZero() || r.approvals != 1 {
			t.Fatal("closed proposal resumed progress reads")
		}
	})
}
