// Package observe describes differences between comparable Factory observations.
package observe

import (
	"fmt"
	"strings"
	"unicode/utf8"

	"synth.local/client/internal/factory"
)

// Feed is local to one watch session. Entries are newest first.
type Feed struct {
	lines [32]string
	used  int
}

func (f *Feed) Entries() []string { return f.lines[:f.used] }

func (f *Feed) Add(message string) {
	if f.used < len(f.lines) {
		f.used++
	}
	copy(f.lines[1:f.used], f.lines[:f.used-1])
	f.lines[0] = message
}

// Compare records a change only when the caller has two consecutive reads
// of the same item. Do not equate arrival/departure on a page with a change.
// The return value is the new entry if the item was observed entering Attention.
func (f *Feed) Compare(before, after factory.Work) string {
	if before.ID == 0 || before.ID != after.ID {
		return ""
	}
	var changes []string
	if before.Category != after.Category {
		changes = append(changes, before.Category+" → "+after.Category)
	} else if before.Status != after.Status {
		changes = append(changes, label(before.Status, "unknown status")+" → "+label(after.Status, "unknown status"))
	}
	if before.Owner != after.Owner {
		changes = append(changes, "owner: "+label(before.Owner, "unassigned")+" → "+label(after.Owner, "unassigned"))
	}
	if before.Actor != after.Actor || before.Waiting != after.Waiting || (before.Category != after.Category && after.Waiting != "") {
		waiting := label(after.Waiting, "")
		if after.Actor != "" {
			waiting = strings.TrimSpace(label(after.Actor, "") + " " + waiting)
		}
		changes = append(changes, label(waiting, "no waiting reason reported"))
	}
	if len(changes) == 0 {
		return ""
	}
	id := fmt.Sprintf("#%d", after.ID)
	if after.IssueNumber > 0 {
		id += fmt.Sprintf(" · GH#%d", after.IssueNumber)
	}
	message := id + "  " + strings.Join(changes, " · ")
	f.Add(message)
	if before.Category != after.Category && after.Category == "attention" {
		return message
	}
	return ""
}

func label(value, fallback string) string {
	if value == "" {
		return fallback
	}
	// A feed entry is a preview; keep full projections in the detail view,
	// not dozens of historical copies of unbounded status/waiting strings.
	const maxBytes = 256
	if len(value) <= maxBytes {
		return value
	}
	end := maxBytes
	for end > 0 && !utf8.RuneStart(value[end]) {
		end--
	}
	return value[:end] + "…"
}
