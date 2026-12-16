package tui

import (
	"image/color"

	"charm.land/lipgloss/v2"
)

// Leave the canvas and body text to the terminal. The selected row reverses
// the focus color against that same canvas, including on 16-color terminals.
// The styles hold the light or the dark value of each tone, by darkBackground.
var (
	accent, heading, quiet, alert, danger, review lipgloss.Style
	ready, link, changes, rail, command, keycap   lipgloss.Style
	focus                                         lipgloss.Style
)

// darkBackground is whether the terminal canvas is dark. Until the terminal
// answers the background query, the board assumes it is.
var darkBackground = true

func init() { setBackground(true) }

// setBackground rebuilds every package style for a dark or a light terminal.
func setBackground(dark bool) {
	darkBackground = dark
	accent = tone("#00676D", "#62E2D6").Bold(true)
	heading = tone("#174B83", "#A4D4FF").Bold(true)
	quiet = tone("#516274", "#9BAFC3")
	alert = tone("#844900", "#FFC46B").Bold(true)
	danger = tone("#A52C44", "#FF93A3").Bold(true)
	review = tone("#6940A0", "#CDA4FF")
	ready = tone("#15643F", "#8FE2A8")
	link = tone("#81296D", "#F5ABEB")
	changes = tone("#884622", "#F3B38D")
	rail = tone("#457582", "#557F90")
	command = tone("#353568", "#D5DCFF").Background(lightDark("#E8E9FA", "#272C49"))
	keycap = command.Bold(true)
	focus = accent.Reverse(true)
}

func lightDark(light, dark string) color.Color {
	return lipgloss.LightDark(darkBackground)(lipgloss.Color(light), lipgloss.Color(dark))
}

func tone(light, dark string) lipgloss.Style {
	return lipgloss.NewStyle().Foreground(lightDark(light, dark))
}

func stateStyle(category string) lipgloss.Style {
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
