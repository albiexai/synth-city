package tui

import (
	"image/color"
	"strings"

	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/x/ansi"
)

// Leave the canvas and body text to the terminal. The selected row reverses
// the focus color against that same canvas, including on 16-color terminals.
// The styles hold the light or the dark value of each tone, by darkBackground.
var (
	accent, heading, quiet, alert, danger, review lipgloss.Style
	ready, link, changes, rail, command           lipgloss.Style
	focus                                         lipgloss.Style
	// Keys and their descriptions, labels, and three heading levels (screen
	// title, section heading, item name). A key never shares its description's style.
	keyStyle, descStyle, labelStyle     lipgloss.Style
	titleStyle, sectionStyle, itemStyle lipgloss.Style
)

// barBackground is the footer bar's background; keys and descriptions sit on it.
var barBackground color.Color

// darkBackground is whether the terminal canvas is dark. Until the terminal
// answers the background query, the board assumes it is.
var darkBackground = true

func init() { setBackground(true) }

// colourPick chooses a tone's ANSI, 256-colour or full-colour value by the terminal's
// colour profile. Until the terminal answers, the board assumes full colour.
var colourPick lipgloss.CompleteFunc = fullColour

func fullColour(_, _, truecolor color.Color) color.Color { return truecolor }

// setColourProfile rebuilds every package style for a terminal's colour profile.
func setColourProfile(pick lipgloss.CompleteFunc) {
	colourPick = pick
	setBackground(darkBackground)
}

// setBackground rebuilds every package style for a dark or a light terminal.
func setBackground(dark bool) {
	darkBackground = dark
	accent = tone16("#00676D", "#62E2D6", ansi.Cyan, ansi.BrightCyan).Bold(true)
	heading = tone("#174B83", "#A4D4FF").Bold(true)
	quiet = tone16("#516274", "#9BAFC3", ansi.Blue, ansi.BrightBlue)
	alert = tone16("#844900", "#FFC46B", ansi.Yellow, ansi.BrightYellow).Bold(true)
	danger = tone256("#A52C44", "#FF93A3", 160, 203, ansi.Red, ansi.BrightRed).Bold(true)
	review = tone("#6940A0", "#CDA4FF")
	ready = tone256("#15643F", "#8FE2A8", 28, 114, ansi.Green, ansi.BrightGreen)
	link = tone16("#81296D", "#F5ABEB", ansi.Magenta, ansi.BrightMagenta)
	changes = tone256("#884622", "#F3B38D", 130, 216, ansi.Yellow, ansi.BrightYellow)
	rail = tone("#457582", "#557F90")
	barBackground = lightDark("#E8E9FA", "#272C49")
	command = tone("#353568", "#D5DCFF").Background(barBackground)
	focus = accent.Reverse(true)
	keyStyle = accent
	descStyle = quiet.Bold(false)
	labelStyle = quiet
	titleStyle = accent
	sectionStyle = heading
	itemStyle = lipgloss.NewStyle().Bold(true)
}

func lightDark(light, dark string) color.Color {
	return lipgloss.LightDark(darkBackground)(lipgloss.Color(light), lipgloss.Color(dark))
}

// tone256 is tone with a chosen 256-colour and 16-colour value for each theme. The automatic
// conversion turns some colours grey, or into another tone's colour: in 256 colours danger became
// grey and in the light theme ready matched accent; in 16 colours danger became white or grey.
func tone256(light, dark string, light256, dark256 int, light16, dark16 ansi.BasicColor) lipgloss.Style {
	hex, indexed, basic := lightDark(light, dark), ansi.IndexedColor(dark256), dark16
	if !darkBackground {
		indexed, basic = ansi.IndexedColor(light256), light16
	}
	return lipgloss.NewStyle().Foreground(colourPick(basic, indexed, hex))
}

// tone16 is tone with a chosen 16-colour value for each theme. A 256-colour terminal still
// converts the full-colour value.
func tone16(light, dark string, light16, dark16 ansi.BasicColor) lipgloss.Style {
	hex, basic := lightDark(light, dark), dark16
	if !darkBackground {
		basic = light16
	}
	return lipgloss.NewStyle().Foreground(colourPick(basic, hex, hex))
}

func tone(light, dark string) lipgloss.Style {
	return lipgloss.NewStyle().Foreground(lightDark(light, dark))
}

// meaning is what a state asks of the reader. One mapping, shared by every screen.
type meaning int

const (
	meaningAction  meaning = iota // needs action: late, overdue, stalled, stale, not bound
	meaningFailed                 // failed or refused
	meaningHealthy                // healthy or done
	meaningRunning                // running
	meaningReview                 // in review
)

// stateStyle is the tone of a meaning. The words stay, so colour never carries the meaning alone.
func stateStyle(m meaning) lipgloss.Style {
	switch m {
	case meaningAction:
		return alert
	case meaningFailed:
		return danger
	case meaningHealthy:
		return ready
	case meaningRunning:
		return accent
	default:
		return review
	}
}

// labelWidth is the label column of a field: the label, then at least one space.
const labelWidth = 12

// wideLabelWidth is the label column of a screen whose labels are longer than 11 characters.
const wideLabelWidth = 16

// field is one labelled line of a screen: a quiet label in a fixed column, no
// colon, and the value in its tone. A long value wraps with a hanging indent at
// the label column. Below 30 columns, the label and value share one line.
func field(p ink, label, value string, tone lipgloss.Style, width int) []string {
	return fieldIn(p, labelWidth, label, value, tone, width)
}

// fieldIn is field with a label column of col columns. A screen whose labels are
// longer than 11 characters uses one wider column for all its fields.
func fieldIn(p ink, col int, label, value string, tone lipgloss.Style, width int) []string {
	value = plain(value)
	if value == "" || width < 1 {
		return nil
	}
	var out []string
	switch {
	case label == "":
		for line := range strings.SplitSeq(ansi.Wrap(value, width, ""), "\n") {
			out = append(out, p.apply(tone, clip(line, width)))
		}
	case width < 30 || width < col+8:
		text := label + " " + value
		for i, line := range strings.Split(ansi.Wrap(text, width, ""), "\n") {
			line = clip(line, width) // Wrap can leave a line wider than a tiny width
			if rest, ok := strings.CutPrefix(line, label+" "); ok && i == 0 {
				out = append(out, p.apply(labelStyle, label+" ")+p.apply(tone, rest))
			} else {
				out = append(out, p.apply(tone, line))
			}
		}
	default:
		label = clip(label, col-1)
		prefix := pad(label, col)
		for _, line := range strings.Split(ansi.Wrap(value, max(1, width-col), ""), "\n") {
			out = append(out, p.apply(labelStyle, prefix)+p.apply(tone, clip(line, max(1, width-col))))
			prefix = strings.Repeat(" ", col)
		}
	}
	return out
}

// bar is the one progress bar: a ready fill and a quiet rest. Callers pass scope > 0.
func bar(p ink, done, scope, cells int) string {
	filled := min(cells, max(0, done*cells/scope))
	return p.apply(ready, strings.Repeat("█", filled)) + p.apply(quiet, strings.Repeat("░", cells-filled))
}

func categoryStyle(category string) lipgloss.Style {
	switch category {
	case "attention":
		return alert
	case "active":
		return accent
	case "review":
		return review
	case "waiting":
		return changes
	case "split":
		return link
	case "deferred":
		return quiet.Italic(true)
	case "finished":
		return ready
	default: // Queued or unknown.
		return quiet
	}
}
