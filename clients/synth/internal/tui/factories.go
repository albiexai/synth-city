package tui

import (
	"context"
	"fmt"
	"io"
	"os"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/ansi"
	"github.com/charmbracelet/x/term"

	"synth.local/client/internal/factory"
)

// Watch gives each board its own lifetime, including all pending reads.
func Watch(ctx context.Context, c *factory.Client, q factory.Query, follow int64, interval time.Duration, name, version string, explicit bool, out io.Writer, opts ...tea.ProgramOption) error {
	pick := !explicit && follow == 0
	first := true
	run := func(ctx context.Context, m tea.Model) error {
		writer := out
		if board, ok := m.(*model); ok {
			observer := &proposalOutput{Writer: out}
			board.proposalOutput, writer = observer, observer
			if file, ok := out.(term.File); ok {
				writer = proposalTerminal{file, observer}
			}
		}
		_, err := tea.NewProgram(m, append(opts, tea.WithContext(ctx), tea.WithOutput(writer))...).Run()
		return err
	}
	for {
		if pick {
			rows, err := factory.KnownFactories()
			if err != nil {
				return err
			}
			if !first || len(rows) > 0 {
				picker := NewFactoryPicker(ctx, rows)
				if err := run(ctx, picker); err != nil || picker.Selected == nil {
					return err
				}
				c, name = picker.Selected, picker.Name
			}
		}
		boardCtx, cancel := context.WithCancel(ctx)
		board := New(boardCtx, c, q, follow, interval, name, version).(*model)
		err := run(boardCtx, board)
		cancel()
		board.waitForRedemption()
		if err != nil || !board.switchFactory {
			return err
		}
		first, pick = false, true
	}
}

// FactoryPicker runs separately from the workboard. No old board messages
// or scheduled reads can reach the next selection.
type FactoryPicker struct {
	ctx                  context.Context
	rows                 []factory.KnownFactory
	index, width, height int
	mode, input, note    string
	target               factory.KnownFactory
	previous             *factory.KnownFactory
	checking             context.Context
	cancel               context.CancelFunc
	Selected             *factory.Client
	Name                 string
}

func NewFactoryPicker(ctx context.Context, rows []factory.KnownFactory) *FactoryPicker {
	return &FactoryPicker{ctx: ctx, rows: rows, width: 80, height: 24}
}

func (p *FactoryPicker) Init() tea.Cmd { return tea.RequestBackgroundColor }

type factoryRemoved struct {
	signOutFailed bool
	err           error
}

type factoryChecked struct {
	ctx    context.Context
	entry  factory.KnownFactory
	client *factory.Client
	err    error
}

func (p *FactoryPicker) check(open bool) tea.Cmd {
	p.mode = "checking"
	p.checking, p.cancel = context.WithCancel(p.ctx)
	ctx, raw, target := p.checking, p.input, p.target
	p.input = ""
	return func() tea.Msg {
		msg := factoryChecked{ctx: ctx}
		if open {
			msg.client, msg.err = target.Open(ctx)
		} else {
			msg.entry, msg.err = factory.ProbeFactory(ctx, raw)
		}
		return msg
	}
}

func (p *FactoryPicker) reload(err error) {
	p.mode, p.note, p.input = "", "", ""
	p.previous = nil
	rows, loadErr := factory.KnownFactories()
	p.rows = rows
	p.index = max(0, min(p.index, len(rows)-1))
	if loadErr != nil {
		p.note = "Cannot read the private factory or session file."
	} else if err != nil {
		p.note = plain(err.Error())
	}
}

func (p *FactoryPicker) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	switch m := msg.(type) {
	case tea.WindowSizeMsg:
		p.width, p.height = m.Width, m.Height
	case tea.BackgroundColorMsg:
		setBackground(m.IsDark())
	case tea.ColorProfileMsg:
		setColourProfile(lipgloss.Complete(m.Profile))
	case tea.PasteMsg:
		if p.mode == "input" {
			p.typeText(m.Content)
		}
	case factoryRemoved:
		p.reload(m.err)
		if m.signOutFailed {
			p.mode = "warning"
		}
	case factoryChecked:
		if p.checking != m.ctx {
			break
		}
		p.cancel()
		p.checking = nil
		if m.err != nil {
			p.reload(m.err)
		} else if m.client != nil {
			p.Selected, p.Name = m.client, p.target.Origin
			if p.target.SignedIn {
				p.Name = p.target.Name + " · " + p.target.Origin
			}
			return p, tea.Quit
		} else {
			p.target = m.entry
			p.previous = m.entry.PreviousAddress(p.rows)
			p.mode = "add"
		}
	case tea.KeyPressMsg:
		key := m.String()
		if p.mode == "removing" {
			// Finish the confirmed removal before accepting another command.
			break
		}
		if p.mode == "quit" {
			// y and Enter quit, and so does Ctrl-C. Any other key closes the question and does nothing else.
			if key == "ctrl+c" || key == "y" || key == "enter" {
				return p, tea.Quit
			}
			p.mode = ""
			break
		}
		if p.mode == "warning" && (key == "esc" || key == "enter") {
			p.mode = ""
			break
		}
		if key == "ctrl+c" || key == "esc" {
			if p.checking != nil {
				p.cancel()
				p.checking = nil
			}
			if key == "ctrl+c" || p.mode == "" {
				return p, tea.Quit
			}
			p.reload(nil)
			break
		}
		switch p.mode {
		case "input":
			switch {
			case key == "enter":
				return p, p.check(false)
			case key == "backspace":
				if r := []rune(p.input); len(r) > 0 {
					p.input = string(r[:len(r)-1])
				}
			case m.Text != "": // a printable key, including space
				p.typeText(m.Text)
			}
		case "add", "remove", "old":
			if key == "n" {
				p.reload(nil)
			} else if key == "y" && p.fits() {
				if p.mode != "add" {
					p.mode = "removing"
					ctx, target := p.ctx, p.target
					return p, func() tea.Msg {
						failed, err := target.Remove(ctx)
						return factoryRemoved{failed, err}
					}
				}
				err := p.target.Add(p.previous)
				old := p.previous
				p.index = len(p.rows)
				p.reload(err)
				if err == nil && old != nil && p.note == "" {
					p.mode = "old"
					p.target = *old
				}
			}
		case "":
			if key == "q" {
				p.mode = "quit" // ask first; Ctrl-C quits at once. The note stays: nothing behind the question changes.
				break
			}
			p.note = ""
			switch key {
			case "a":
				p.mode = "input"
			case "j", "down":
				if p.index+1 < len(p.rows) {
					p.index++
				}
			case "k", "up":
				p.index = max(0, p.index-1)
			case "enter", "r":
				if len(p.rows) > 0 {
					p.target = p.rows[p.index]
					if key == "enter" {
						return p, p.check(true)
					}
					p.mode = "remove"
				}
			}
		}
	}
	return p, nil
}

// typeText adds typed or pasted text to the address.
func (p *FactoryPicker) typeText(text string) {
	if len(p.input)+len(text) > 512 {
		p.mode, p.input = "", ""
		p.note = "Address too long. Enter it again."
		return
	}
	p.input += text
}

func (p *FactoryPicker) prompt() []string {
	lines := []string{"Add this factory?"}
	if p.mode == "remove" {
		lines[0] = "Remove this factory and its local session?"
	}
	if p.mode == "old" {
		lines[0] = "Added. Remove the old address and its local session?"
	}
	if p.mode == "add" && p.previous != nil {
		lines = append(lines, "Same instance as "+p.previous.Origin, "Add separately and clear any session at the new address.")
	}
	lines = append(lines, p.target.Origin)
	if (p.mode == "remove" || p.mode == "old") && p.target.SignedIn {
		lines = append(lines, "The client will try to sign out before local removal.")
	}
	lines = append(lines, "y yes  n no") // view draws this last line as the footer bar
	var out []string
	for _, line := range lines {
		// All prompt text, including both canonical origins, is ASCII.
		width := max(1, p.width)
		for len(line) > width {
			out = append(out, line[:width])
			line = line[width:]
		}
		out = append(out, line)
	}
	return out
}

func (p *FactoryPicker) fits() bool {
	return p.width >= 20 && p.height >= 6 && len(p.prompt())+2 <= p.height
}

// View is the picker on the alternate screen. Tests read view.
func (p *FactoryPicker) View() tea.View {
	v := tea.NewView(p.view())
	v.AltScreen = true
	return v
}

func (p *FactoryPicker) view() string {
	if p.width < 20 || p.height < 6 {
		return "Enlarge terminal"
	}
	_, noColor := os.LookupEnv("NO_COLOR")
	paint := ink(!noColor)
	if p.mode == "quit" {
		return renderQuit(p.width, p.height, paint)
	}
	lines := []string{screenTitle(paint, "Factories", p.width), ""}
	switch p.mode {
	case "removing":
		lines = append(lines, "Removing factory…")
	case "warning":
		warning := ansi.Wrap("Sign-out failed.\nThe controller session stays valid until it expires.\nEnter to return", p.width, "")
		if strings.Count(warning, "\n")+3 > p.height {
			return warning
		}
		lines = append(lines, strings.Split(warning, "\n")...)
	case "checking":
		lines = append(lines, "Checking factory…", commandBar(paint, "Esc cancel", p.width))
	case "input":
		text := plain(p.input)
		if strings.ContainsAny(text, "@?#") {
			text = "Invalid address"
		}
		lines = append(lines, "Enter an HTTPS origin or a loopback HTTP origin.", "> "+text, commandBar(paint, "Enter check  Esc cancel", p.width))
	case "add", "old", "remove":
		if !p.fits() {
			return "Enlarge terminal to confirm"
		}
		prompt := p.prompt()
		prompt[len(prompt)-1] = commandBar(paint, prompt[len(prompt)-1], p.width)
		lines = append(lines, prompt...)
	default:
		if len(p.rows) == 0 {
			lines = append(lines, "No saved factories.")
		}
		count := (p.height - 4) / 2
		first := max(0, p.index-count+1)
		for i := first; i < min(len(p.rows), first+count); i++ {
			row := p.rows[i]
			state := "Signed out"
			if row.SignedIn {
				state = "Signed in"
			}
			title := fmt.Sprintf("%s · %s", state, plain(row.Name))
			if i == p.index {
				title = paint.selection("> "+title, p.width)
			} else {
				title = paint.apply(itemStyle, clip("  "+title, p.width))
			}
			lines = append(lines, title, "  "+row.Origin)
		}
		lines = append(lines, commandBar(paint, "↑/↓ select  Enter open  a add  r remove  q quit (asks)", p.width))
	}
	if p.note != "" {
		lines = append(lines, p.note)
	}
	for i := range lines {
		lines[i] = clip(lines[i], p.width)
	}
	return strings.Join(lines, "\n")
}
