package main

import (
	"bytes"
	"context"
	"errors"
	"image/jpeg"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// fromPhone downloads through the library, with the client that openPhone gave it.
func fromPhone(t *testing.T, limit int64, url string) (string, int64) {
	t.Helper()
	s, _ := start(t, t.TempDir(), false)
	s.maxDownload = limit
	p, err := openPhone(context.Background(), s, false)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { p.db.Close() })
	return download(context.Background(), s.dir, func(ctx context.Context, out *os.File) error {
		_, err := p.client.DangerousInternals().DownloadPossiblyEncryptedMediaWithRetriesToFile(ctx, url, nil, out)
		return err
	})
}

func TestMediaClientStopsAtTheSizeLimit(t *testing.T) {
	for name, c := range map[string]struct {
		size   int
		stated bool
		want   string
	}{"at the limit": {132, true, "ok"}, "stated too large": {133, true, "too_large"}, "too large": {5000, false, "too_large"}} {
		var hits atomic.Int32
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			hits.Add(1)
			if !c.stated {
				w.(http.Flusher).Flush() // no length in the answer
			}
			w.Write(make([]byte, c.size))
		}))
		result, size := fromPhone(t, 100, server.URL) // 100 and the 32 bytes of a file on the server
		server.Close()
		if result != c.want || (result == "ok") != (size == int64(c.size)) || hits.Load() != 1 {
			t.Errorf("%s: %q, %d bytes, %d requests", name, result, size, hits.Load())
		}
	}
	// The stated size must not reach the library, which sets the space aside before it reads.
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.Write(make([]byte, 500)) }))
	defer server.Close()
	resp, err := mediaClient(100, http.DefaultTransport).Get(server.URL)
	if err != nil || resp.ContentLength != -1 {
		t.Fatalf("stated size: %v %v", resp.ContentLength, err)
	}
	resp.Body.Close()
	// An upload is not a download: its answer has no limit.
	resp, err = mediaClient(100, http.DefaultTransport).Post(server.URL, "text/plain", strings.NewReader("x"))
	if err != nil || resp.ContentLength != 500 {
		t.Fatalf("upload answer: %v %v", resp.ContentLength, err)
	}
	resp.Body.Close()
}

func TestMediaClientRefusesARedirect(t *testing.T) {
	var followed atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { followed.Add(1) }))
	defer target.Close()
	server := httptest.NewServer(http.RedirectHandler(target.URL, http.StatusFound))
	defer server.Close()
	if result, _ := fromPhone(t, 100, server.URL); result != "redirect" || followed.Load() != 0 {
		t.Errorf("result %q, followed %d times", result, followed.Load())
	}
}

func TestDownloadUsesAnUnlinkedFile(t *testing.T) {
	dir := t.TempDir()
	result, size := download(context.Background(), dir, func(_ context.Context, out *os.File) error {
		if _, err := os.Stat(out.Name()); !errors.Is(err, os.ErrNotExist) {
			t.Errorf("the file has a name during the download: %v", err)
		}
		_, err := out.WriteString("spike")
		return err
	})
	if left, _ := os.ReadDir(dir); result != "ok" || size != 5 || len(left) != 0 {
		t.Errorf("%q, %d bytes, %d files left", result, size, len(left))
	}
}

func TestDownloadErrorTextIsNotRecorded(t *testing.T) {
	s, _ := start(t, t.TempDir(), true)
	s.message(incoming{ID: "A", Chat: fakeSelf, Sender: fakeSelf, SentTo: fakeSelf, Kind: "other", FromMe: true, fetch: func(context.Context, *os.File) error {
		return errors.New("GET https://host/MARKER?hash=MARKER failed")
	}})
	s.downloads.Wait()
	if got := results(t, s); !strings.Contains(got, `"result":"failed"`) || strings.Contains(got, "MARKER") {
		t.Errorf("results:\n%s", got)
	}
}

func TestDownloadWaitsAndStopEndsTheWait(t *testing.T) {
	s, _ := start(t, t.TempDir(), true)
	var at time.Time
	fetch := func(context.Context, *os.File) error { at = time.Now(); return nil }
	begin := time.Now()
	s.downloadAfter = 50 * time.Millisecond
	s.message(incoming{ID: "A", Chat: fakeSelf, Sender: fakeSelf, SentTo: fakeSelf, FromMe: true, fetch: fetch})
	s.downloads.Wait()
	if at.Sub(begin) < s.downloadAfter {
		t.Errorf("downloaded after %v", at.Sub(begin))
	}
	ctx, stop := context.WithCancel(context.Background())
	stop()
	s.ctx, s.downloadAfter, at = ctx, time.Hour, time.Time{}
	s.message(incoming{ID: "B", Chat: fakeSelf, Sender: fakeSelf, SentTo: fakeSelf, FromMe: true, fetch: fetch})
	s.downloads.Wait()
	if got := results(t, s); !at.IsZero() || !strings.Contains(got, `"result":"cancelled"`) {
		t.Errorf("fetched at %v:\n%s", at, got)
	}
}

func TestEachMadeFileIsWhatItSays(t *testing.T) {
	for _, kind := range fileKinds {
		f := trialFile(kind)
		ok := bytes.Contains(f.Data, []byte(marker))
		switch kind {
		case "jpg":
			_, err := jpeg.Decode(bytes.NewReader(f.Data))
			ok = err == nil
		case "pdf":
			// The last number is the place of the table of objects.
			var at int
			_, tail, _ := bytes.Cut(f.Data, []byte("startxref\n"))
			for _, c := range tail[:bytes.IndexByte(tail, '\n')] {
				at = at*10 + int(c-'0')
			}
			ok = bytes.HasPrefix(f.Data, []byte("%PDF-")) && bytes.HasPrefix(f.Data[at:], []byte("xref\n"))
		}
		if !ok || f.Name != "spike-file."+kind || f.Type == "" || !bytes.Equal(f.Data, trialFile(kind).Data) {
			t.Errorf("%s: %q %q, %d bytes", kind, f.Name, f.Type, len(f.Data))
		}
	}
}

// Guard: a message that arrives while the program closes starts no download.
func TestNoDownloadStartsWhileTheProgramCloses(t *testing.T) {
	s, _ := start(t, t.TempDir(), true)
	release := make(chan struct{})
	s.message(incoming{ID: "A", Chat: fakeSelf, Sender: fakeSelf, SentTo: fakeSelf, FromMe: true,
		fetch: func(context.Context, *os.File) error { <-release; return nil }})
	done := make(chan struct{})
	go func() { s.finishDownloads(); close(done) }()
	for closing := false; !closing; {
		s.mu.Lock()
		closing = s.closing
		s.mu.Unlock()
	}
	fetched := false
	s.message(incoming{ID: "B", Chat: fakeSelf, Sender: fakeSelf, SentTo: fakeSelf, FromMe: true,
		fetch: func(context.Context, *os.File) error { fetched = true; return nil }})
	select {
	case <-done:
		t.Error("the wait ended before the running download")
	default:
	}
	close(release)
	<-done
	s.downloads.Wait()
	if got := results(t, s); fetched || strings.Count(got, `"event":"download"`) != 1 {
		t.Errorf("fetched %v:\n%s", fetched, got)
	}
}

type sink struct{ read *int }

func (s sink) RoundTrip(r *http.Request) (*http.Response, error) {
	if r.Body != nil {
		data, err := io.ReadAll(r.Body)
		*s.read = len(data)
		if err != nil {
			return nil, err
		}
	}
	return &http.Response{StatusCode: http.StatusOK, Body: http.NoBody}, nil
}

// The kill during an upload comes when half of the body was handed on, and only for an upload.
func TestTheUploadKillPointIsReachedHalfway(t *testing.T) {
	for method, want := range map[string][]int{http.MethodPost: {50}, http.MethodGet: nil} {
		var read int
		var reached []int
		body := &counted{Reader: strings.NewReader(strings.Repeat("x", 100))}
		h := halfway{sink{&read}, func() {
			if len(reached) == 0 {
				reached = append(reached, body.n)
			}
		}}
		r, err := http.NewRequest(method, "http://upload.invalid/x", body)
		if err != nil {
			t.Fatal(err)
		}
		r.ContentLength = 100
		if _, err := h.RoundTrip(r); err != nil {
			t.Fatal(err)
		}
		if !slices.Equal(reached, want) || read != 100 {
			t.Errorf("%s: reached after %v bytes, want %v; %d handed on", method, reached, want, read)
		}
	}
}

type counted struct {
	io.Reader
	n int
}

func (c *counted) Read(p []byte) (int, error) {
	n, err := c.Reader.Read(p)
	c.n += n
	return n, err
}
