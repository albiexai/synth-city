package observe

import (
	"fmt"
	"strings"
	"testing"

	"synth.local/client/internal/factory"
)

func TestFeedRecordsEvidenceNotPolls(t *testing.T) {
	var f Feed
	a := factory.Work{ID: 7, IssueNumber: 82, Category: "active", Owner: "Bee"}
	b := a
	b.ID = 9
	b.Category = "attention"
	f.Compare(a, b)
	b = a
	b.Title = "Renamed issue"
	f.Compare(a, b)
	if len(f.Entries()) != 0 {
		t.Fatalf("unrelated or cosmetic changes: %v", f.Entries())
	}
	b.Owner, b.Actor, b.Waiting = "", "Director", "choose release branch"
	f.Compare(a, b)
	if s := f.Entries()[0]; !strings.Contains(s, "#7 · GH#82") || !strings.Contains(s, "Bee → unassigned") || !strings.Contains(s, "choose release branch") {
		t.Fatalf("missing evidence: %q", s)
	}
	for i := 1; i <= 100; i++ {
		a.ID = int64(i)
		b = a
		b.Category = "attention"
		if jump := f.Compare(a, b); !strings.Contains(jump, "active → attention") {
			t.Fatalf("no attention entry: %q", jump)
		}
	}
	entries := f.Entries()
	if len(entries) >= 100 {
		t.Fatal("unbounded history")
	}
	for i, s := range entries {
		if !strings.HasPrefix(s, fmt.Sprintf("#%d ", 100-i)) {
			t.Fatalf("out of order or stale entry %d: %q", i, s)
		}
	}
}

func TestVeryLongReasonsRemainUTF8Previews(t *testing.T) {
	var f Feed
	a := factory.Work{ID: 99, Category: "active"}
	b := a
	b.Waiting = strings.Repeat("決", 5000)
	f.Compare(a, b)
	s := f.Entries()[0]
	if len(s) >= len(b.Waiting) || !strings.Contains(s, "決") || !strings.HasSuffix(s, "…") || strings.ToValidUTF8(s, "") != s {
		t.Fatalf("long waiting reason wasn't a bounded UTF-8 preview")
	}
}
