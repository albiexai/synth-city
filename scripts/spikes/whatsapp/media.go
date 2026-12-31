package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"image"
	"image/color"
	"image/jpeg"
	"io"
	"net/http"
	"os"
	"time"

	"go.mau.fi/whatsmeow"
)

// marker stands in the text of every file that the program makes. A test looks for it.
const marker = "spike-marker"

var fileKinds = []string{"jpg", "pdf", "txt", "md", "csv", "json", "log"}

// trial is a file that the program makes itself. The same kind always gives the same bytes, so
// an unfinished send goes again as the same file.
type trial struct {
	Name, Type string
	Data       []byte
}

func trialFile(kind string) trial {
	f := trial{Name: "spike-file." + kind}
	switch kind {
	case "jpg":
		f.Type = "image/jpeg"
		picture := image.NewRGBA(image.Rect(0, 0, 64, 64))
		for y := range 64 {
			for x := range 64 {
				picture.Set(x, y, color.RGBA{R: uint8(4 * x), G: uint8(4 * y), B: 128, A: 255})
			}
		}
		var out bytes.Buffer
		_ = jpeg.Encode(&out, picture, nil) // a buffer does not fail
		f.Data = out.Bytes()
	case "pdf":
		f.Type, f.Data = "application/pdf", blankPDF()
	case "md":
		f.Type, f.Data = "text/markdown", []byte("# "+marker+"\n\n- one\n")
	case "csv":
		f.Type, f.Data = "text/csv", []byte("n,text\n1,"+marker+"\n")
	case "json":
		f.Type, f.Data = "application/json", []byte(`{"text":"`+marker+`"}`+"\n")
	default: // txt and log
		f.Type, f.Data = "text/plain", []byte(marker+"\n")
	}
	return f
}

// blankPDF is one empty page, with the offsets that a reader checks.
func blankPDF() []byte {
	objects := []string{"<</Type/Catalog/Pages 2 0 R>>", "<</Type/Pages/Kids[3 0 R]/Count 1>>",
		"<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>"}
	out := bytes.NewBufferString("%PDF-1.4\n")
	table := fmt.Sprintf("xref\n0 %d\n0000000000 65535 f \n", len(objects)+1)
	for i, object := range objects {
		table += fmt.Sprintf("%010d 00000 n \n", out.Len())
		fmt.Fprintf(out, "%d 0 obj%s endobj\n", i+1, object)
	}
	at := out.Len()
	fmt.Fprintf(out, "%strailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n", table, len(objects)+1, at)
	return out.Bytes()
}

// halfway reaches a kill point when half of an upload was handed to the network layer. That
// the half left this machine is not known.
type halfway struct {
	base  http.RoundTripper
	reach func()
}

func (h halfway) RoundTrip(r *http.Request) (*http.Response, error) {
	if r.Method == http.MethodPost && r.Body != nil && r.ContentLength > 1 {
		r = r.Clone(r.Context())
		r.Body = &half{r.Body, r.ContentLength / 2, h.reach}
	}
	return h.base.RoundTrip(r)
}

type half struct {
	io.ReadCloser
	left  int64
	reach func()
}

func (b *half) Read(p []byte) (int, error) {
	if b.left <= 0 {
		b.reach()
	} else if int64(len(p)) > b.left {
		p = p[:b.left]
	}
	n, err := b.ReadCloser.Read(p)
	b.left -= int64(n)
	return n, err
}

var errTooLarge = errors.New("the file is above the size limit")

// mediaClient is the library's client for files. It follows no redirect and reads no download
// above limit bytes. Both guards answer through the response, because the library tries again
// when the client returns an error.
func mediaClient(limit int64, base http.RoundTripper) *http.Client {
	return &http.Client{
		Transport: capped{base, limit},
		Timeout:   5 * time.Minute,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
}

type capped struct {
	base  http.RoundTripper
	limit int64
}

func (c capped) RoundTrip(r *http.Request) (*http.Response, error) {
	resp, err := c.base.RoundTrip(r)
	if err != nil || r.Method != http.MethodGet { // the client also carries uploads
		return resp, err
	}
	body := &cappedBody{resp.Body, c.limit}
	if resp.ContentLength > c.limit {
		body.left, resp.ContentLength = -1, -1 // the library would set the space aside first
	}
	resp.Body = body
	return resp, nil
}

type cappedBody struct {
	io.ReadCloser
	left int64 // below 0: the answer is too large
}

func (b *cappedBody) Read(p []byte) (int, error) {
	if b.left < 0 {
		return 0, errTooLarge
	}
	if int64(len(p)) > b.left {
		p = p[:b.left+1]
	}
	n, err := b.ReadCloser.Read(p)
	if b.left -= int64(n); b.left < 0 {
		return 0, errTooLarge
	}
	return n, err
}

// download fetches into a file that has no name any more, so nothing stays when the program
// stops. It returns a fixed result word and the size. The library's error is not kept: it can
// hold the address of the file.
func download(ctx context.Context, dir string, fetch func(context.Context, *os.File) error) (string, int64) {
	file, err := os.CreateTemp(dir, "media-*")
	if err != nil {
		return "no_file", 0
	}
	defer file.Close()
	if os.Remove(file.Name()) != nil {
		return "no_file", 0
	}
	err = fetch(ctx, file)
	var status whatsmeow.DownloadHTTPError
	switch {
	case err == nil:
		info, err := file.Stat()
		if err != nil {
			return "no_file", 0
		}
		return "ok", info.Size()
	case errors.Is(err, errTooLarge):
		return "too_large", 0
	case ctx.Err() != nil:
		return "cancelled", 0
	case errors.As(err, &status) && status.Response != nil && status.StatusCode/100 == 3:
		return "redirect", 0
	}
	return "failed", 0
}
