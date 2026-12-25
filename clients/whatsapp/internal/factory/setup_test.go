package factory

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

const (
	fakeToken = "fake-token"
	marker    = "zebra-marker"
	// fullAnswer is a set-up answer with both fields.
	fullAnswer = `{"own_number":true,"account_bound":false}`
)

// fake is a factory on a loopback port.
func fake(t *testing.T, handler http.HandlerFunc) *Factory {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	factory, err := New(server.URL, "1.2.3")
	if err != nil {
		t.Fatal(err)
	}
	return factory
}

func TestSetupCheckNamesTheMode(t *testing.T) {
	for _, own := range []bool{true, false} {
		var request string
		factory := fake(t, func(w http.ResponseWriter, r *http.Request) {
			body, _ := io.ReadAll(r.Body)
			request = fmt.Sprintf("%s %s %s %s %s", r.Method, r.URL.Path,
				r.Header.Get("Authorization"), r.Header.Get("Content-Type"), body)
			fmt.Fprintf(w, `{"own_number":%t,"account_bound":%t}`, own, !own)
		})
		setup, err := factory.CheckSetup(context.Background(), fakeToken)
		if err != nil || setup != (Setup{OwnNumber: own, AccountBound: !own}) {
			t.Errorf("own number %t: CheckSetup = %+v, %v", own, setup, err)
		}
		want := `POST /api/v1/conversation/connector/setup Bearer fake-token application/json {"protocol":1,"version":"1.2.3"}`
		if request != want {
			t.Errorf("request = %q, want %q", request, want)
		}
	}
}

// refused runs the check and returns the error text, which must repeat neither
// the token nor the answer.
func refused(t *testing.T, factory *Factory, token, what string) string {
	t.Helper()
	setup, err := factory.CheckSetup(context.Background(), token)
	if err == nil {
		t.Errorf("%s: accepted as %+v", what, setup)
		return ""
	}
	if text := err.Error(); strings.Contains(text, marker) || strings.Contains(text, fakeToken) {
		t.Errorf("%s: the error repeats input: %q", what, text)
	}
	return err.Error()
}

// answering is a factory that gives one answer.
func answering(t *testing.T, status int, body string) *Factory {
	t.Helper()
	return fake(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(status)
		io.WriteString(w, body)
	})
}

func TestSetupCheckRefusals(t *testing.T) {
	for status, say := range map[int]string{
		401: "refused the token",
		403: "its own host",
		404: "4.7 or later",
		405: "4.7 or later",
		409: "WhatsApp is off",
		426: "protocol 1",
		500: "status 500",
	} {
		body := fmt.Sprintf(`{"detail":"%s %s","own_number":true}`, marker, fakeToken)
		what := fmt.Sprintf("status %d", status)
		if text := refused(t, answering(t, status, body), fakeToken, what); !strings.Contains(text, say) {
			t.Errorf("%s: error %q does not say %q", what, text, say)
		}
	}
	for _, body := range []string{`{}`, `{"account_bound":true}`, `{"own_number":null}`, marker} {
		refused(t, answering(t, 200, body), fakeToken, "answer "+body)
	}

	// The token must not follow a redirect.
	followed := 0
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		followed++
		io.WriteString(w, fullAnswer)
	}))
	defer target.Close()
	for _, status := range []int{302, 307} {
		refused(t, fake(t, func(w http.ResponseWriter, r *http.Request) {
			http.Redirect(w, r, target.URL, status)
		}), fakeToken, "redirect")
	}

	// A token that cannot be right is not sent.
	sent := 0
	counting := fake(t, func(w http.ResponseWriter, _ *http.Request) {
		sent++
		io.WriteString(w, fullAnswer)
	})
	for _, token := range []string{"", "two words", "line\nbreak", "tab\t", "né"} {
		refused(t, counting, token, fmt.Sprintf("token %q", token))
	}
	if followed != 0 || sent != 0 {
		t.Errorf("requests: %d to the redirect target, %d with a bad token; want none", followed, sent)
	}

	gone := httptest.NewServer(http.NotFoundHandler())
	gone.Close()
	factory, err := New(gone.URL, "1.2.3")
	if err != nil {
		t.Fatal(err)
	}
	if text := refused(t, factory, fakeToken, "no factory"); !strings.Contains(text, "did not answer") {
		t.Errorf("no factory: %q", text)
	}
}

func TestSetupCheckRefusesUnknownBinding(t *testing.T) {
	for _, body := range []string{`{"own_number":true}`, `{"own_number":true,"account_bound":null}`} {
		refused(t, answering(t, 200, body), fakeToken, "answer "+body)
	}
}

func TestSetupCheckRefusesWrongType(t *testing.T) {
	body := `{"own_number":true,"account_bound":"yes"}`
	refused(t, answering(t, 200, body), fakeToken, "answer "+body)
}

// The cause of a failed request can quote what the other side sent.
func TestSetupCheckDropsTheCause(t *testing.T) {
	factory := fake(t, func(w http.ResponseWriter, _ *http.Request) {
		connection, _, err := w.(http.Hijacker).Hijack()
		if err != nil {
			t.Error(err)
			return
		}
		defer connection.Close()
		io.WriteString(connection, marker+" "+marker+"\r\n\r\n")
	})
	if text := refused(t, factory, fakeToken, "a malformed answer"); !strings.Contains(text, "did not answer") {
		t.Errorf("a malformed answer: %q", text)
	}
}

func TestRefusesRemoteFactory(t *testing.T) {
	for _, address := range []string{
		"http://127.0.0.1:8000", "http://127.0.0.1:8000/", "http://127.8.9.10:1", "http://[::1]:65535",
	} {
		if _, err := New(address, "1"); err != nil {
			t.Errorf("%s is refused: %v", address, err)
		}
	}
	for _, address := range []string{
		"", "127.0.0.1:8000", "https://127.0.0.1:8000", "ftp://127.0.0.1:8000",
		"http://localhost:8000", "http://example.com:8000", "http://192.168.1.5:8000",
		"http://10.0.0.1:8000", "http://0.0.0.0:8000", "http://[::]:8000", "http://[2001:db8::1]:8000",
		"http://127.0.0.1", "http://127.0.0.1:0", "http://127.0.0.1:65536", "http://::1:8000",
		"http://[::1%25lo]:8000", "http://" + marker + "@127.0.0.1:8000", "http://127.0.0.1:8000/" + marker,
		"http://127.0.0.1:8000?a=1", "http://127.0.0.1:8000?", "http://127.0.0.1:8000#a",
		"http://127.0.0.1:8000@example.com:80",
	} {
		_, err := New(address, "1")
		if err == nil {
			t.Errorf("%q is accepted", address)
		} else if strings.Contains(err.Error(), marker) {
			t.Errorf("%q: the error repeats the address: %v", address, err)
		}
	}
}
