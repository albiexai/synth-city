package logx

import (
	"errors"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"
)

const marker = "zebra-marker"

type markerError struct{ text string }

func (e markerError) Error() string { return e.text }

func TestLogsHaveNoText(t *testing.T) {
	var out strings.Builder
	log := New(&out)
	library := log.Library()

	err := fmt.Errorf("dial %s: %w", marker, errors.New(marker))
	for _, write := range []func(string, ...any){library.Debugf, library.Infof, library.Warnf, library.Errorf} {
		write(marker+" %s %v", marker, err)
		write("%s", marker)
		write(marker)
	}
	log.Write(Started, Status(503), Count(3), Elapsed(1500*time.Millisecond), ErrorType(err))
	log.Write(Stopped, ErrorType(markerError{marker}), ErrorType(nil))

	want := strings.Repeat("event=library_warning\n", 3) +
		strings.Repeat("event=library_error\n", 3) +
		"event=started status=503 count=3 elapsed=1.5s error_type=*fmt.wrapError\n" +
		"event=stopped error_type=logx.markerError error_type=<nil>\n"
	if got := out.String(); got != want {
		t.Errorf("log = %q, want %q", got, want)
	}

	// The library logs from many goroutines; the race detector checks this.
	var done sync.WaitGroup
	for range 8 {
		done.Go(func() { library.Errorf(marker) })
	}
	done.Wait()
	if strings.Contains(out.String(), marker) {
		t.Errorf("the marker is in the log: %q", out.String())
	}
}
