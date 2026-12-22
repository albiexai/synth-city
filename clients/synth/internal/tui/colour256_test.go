package tui

import (
	"fmt"
	"image/color"
	"slices"
	"testing"

	tea "charm.land/bubbletea/v2"
	"charm.land/lipgloss/v2"
	"github.com/charmbracelet/colorprofile"
	"github.com/charmbracelet/x/ansi"
)

// toneStyles is every tone of the theme, by name.
func toneStyles() map[string]lipgloss.Style {
	return map[string]lipgloss.Style{
		"accent": accent, "heading": heading, "quiet": quiet, "alert": alert, "danger": danger,
		"review": review, "ready": ready, "link": link, "changes": changes, "rail": rail,
	}
}

// as256 is what a 256-colour terminal shows for a colour: the value the board chose, or
// else the nearest 256-colour value, which is what the terminal's output conversion does.
func as256(c color.Color) ansi.IndexedColor { return ansi.Convert256(c) }

func rgb(c color.Color) (r, g, b int) {
	r16, g16, b16, _ := c.RGBA()
	return int(r16 >> 8), int(g16 >> 8), int(b16 >> 8)
}

func distance(a, b color.Color) int {
	ar, ag, ab := rgb(a)
	br, bg, bb := rgb(b)
	return (ar-br)*(ar-br) + (ag-bg)*(ag-bg) + (ab-bb)*(ab-bb)
}

// with256 sets the board up for a 256-colour terminal, dark or light, and sets it back after.
func with256(t *testing.T, dark bool) {
	t.Helper()
	withColour(t, dark)
	setColourProfile(lipgloss.Complete(colorprofile.ANSI256))
	t.Cleanup(func() { setColourProfile(fullColour) })
}

// with16 sets the board up for a 16-colour terminal, dark or light, and sets it back after.
func with16(t *testing.T, dark bool) {
	t.Helper()
	withColour(t, dark)
	setColourProfile(lipgloss.Complete(colorprofile.ANSI))
	t.Cleanup(func() { setColourProfile(fullColour) })
}

// as16 is what a 16-colour terminal shows for a colour: the value the board chose, or
// else the nearest of the 16 colours, which is what the terminal's output conversion does.
func as16(c color.Color) ansi.BasicColor { return ansi.Convert16(c) }

func TestTonesStayApartInLimitedColours(t *testing.T) {
	keys := []string{"accent", "ready", "alert", "danger", "quiet"}
	// In 256 colours every tone keeps its own colour. In 16 colours only the tones that the
	// board asks the reader to tell apart (the keys, and link, which must not look like danger) must,
	// because 16 colours are too few for ten.
	for _, p := range []struct {
		name     string
		set      func(*testing.T, bool)
		shown    func(color.Color) color.Color
		minRed   int
		distinct []string
	}{
		{"256 colours", with256, func(c color.Color) color.Color { return as256(c) }, 150, nil},
		{"16 colours", with16, func(c color.Color) color.Color { return as16(c) }, 128, append(slices.Clone(keys), "link")},
	} {
		for _, dark := range []bool{true, false} {
			t.Run(p.name+"/"+map[bool]string{true: "dark", false: "light"}[dark], func(t *testing.T) {
				p.set(t, dark)
				tones := toneStyles()
				shown := map[string]color.Color{}
				for name, st := range tones {
					shown[name] = p.shown(st.GetForeground())
					t.Logf("%-8s %v", name, shown[name])
				}
				// danger is red: the red channel leads the other two by a wide margin, and it is not grey.
				r, g, b := rgb(shown["danger"])
				if r < p.minRed || r < 2*g || r < 2*b {
					t.Errorf("danger is %v (#%02X%02X%02X) in %s, which is not clearly red", shown["danger"], r, g, b, p.name)
				}
				// No two of these tones share a colour. The keys also stay visibly apart.
				same := p.distinct
				if same == nil {
					for name := range tones {
						same = append(same, name)
					}
				}
				for _, a := range same {
					for _, b := range same {
						if a < b && shown[a] == shown[b] {
							t.Errorf("%s and %s are both %v in %s", a, b, shown[a], p.name)
						}
					}
				}
				for i, a := range keys {
					for _, b := range keys[i+1:] {
						if d := distance(shown[a], shown[b]); d < 60*60 {
							t.Errorf("%s (%v) and %s (%v) are too close in %s: distance² %d", a, shown[a], b, shown[b], p.name, d)
						}
					}
				}
			})
		}
	}
}

// Full-colour output does not change: with the full-colour profile every tone is its own hex value.
func TestFullColourTonesKeepTheirValues(t *testing.T) {
	want := map[bool]map[string]string{
		true:  {"danger": "#FF93A3", "ready": "#8FE2A8", "changes": "#F3B38D"},
		false: {"danger": "#A52C44", "ready": "#15643F", "changes": "#884622"},
	}
	for dark, tones := range want {
		withColour(t, dark)
		for name, hex := range tones {
			r, g, b := rgb(toneStyles()[name].GetForeground())
			if got := fmt.Sprintf("#%02X%02X%02X", r, g, b); got != hex {
				t.Errorf("dark %v: %s is %s in full colour, want %s", dark, name, got, hex)
			}
		}
	}
}

func TestColourProfileMessageChoosesTheLimitedColourValues(t *testing.T) {
	withColour(t, true)
	t.Cleanup(func() { setColourProfile(fullColour) })
	for _, update := range []func(tea.Msg){
		func(msg tea.Msg) { m, _ := testModel(t, 0); m.Update(msg) },
		func(msg tea.Msg) { NewFactoryPicker(t.Context(), nil).Update(msg) },
	} {
		setColourProfile(fullColour)
		update(tea.ColorProfileMsg{Profile: colorprofile.ANSI256})
		if _, ok := danger.GetForeground().(ansi.IndexedColor); !ok {
			t.Fatal("a 256-colour terminal did not get the chosen 256-colour value for danger")
		}
		update(tea.ColorProfileMsg{Profile: colorprofile.ANSI})
		if _, ok := danger.GetForeground().(ansi.BasicColor); !ok {
			t.Fatal("a 16-colour terminal did not get the chosen 16-colour value for danger")
		}
		update(tea.ColorProfileMsg{Profile: colorprofile.TrueColor})
		if _, ok := danger.GetForeground().(ansi.IndexedColor); ok {
			t.Fatal("a full-colour terminal got a 256-colour value")
		}
	}
}
