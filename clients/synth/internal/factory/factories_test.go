package factory

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

const northID = "45faeb50-f0db-46e7-9e94-743810c20821"

func TestSavedFactoryRequiresMatchingIdentityBeforeOpening(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case statusPath:
			if r.Header.Get(sessionHeader) != "" {
				t.Error("credential on public check")
			}
			fmt.Fprintf(w, `{"instance_id":%q,"signin_enabled":true}`, northID)
		case "/api/v1/auth/me":
			instance := northID
			if r.Header.Get(sessionHeader) != "matching-fixture" {
				instance = "536d0825-ffd2-400e-8aa1-a8efe1451cc5"
			}
			fmt.Fprintf(w, `{"instance_id":%q,"display_name":"User","role":"member","factory_name":"Workshop"}`, instance)
		default:
			t.Error("unexpected request")
		}
	}))
	defer server.Close()
	row, err := ProbeFactory(t.Context(), server.URL)
	if err != nil || row.Add(nil) != nil {
		t.Fatal("cannot add")
	}
	store := FileSessionStore(DefaultSessionPath())
	if err := store.Save(row.Origin, "wrong-fixture"); err != nil {
		t.Fatal(err)
	}
	if _, err := row.Open(t.Context()); err == nil {
		t.Fatal("opened mismatched factory")
	}
	if err := store.Save(row.Origin, "matching-fixture"); err != nil {
		t.Fatal(err)
	}
	if _, err := row.Open(t.Context()); err != nil {
		t.Fatal(err)
	}
	list, err := KnownFactories()
	if err != nil || len(list) != 1 || list[0].Name != "Workshop" || !list[0].SignedIn {
		t.Fatal("missing verified label")
	}
}

func TestFactoryAddresses(t *testing.T) {
	for raw, want := range map[string]string{
		"HTTPS://North.Example/": "https://north.example:443", "https://xn--bcher-kva.example:8443": "https://xn--bcher-kva.example:8443",
		"http://127.0.0.1:8000": "http://127.0.0.1:8000", "http://[::1]": "http://[::1]:80", "http://localhost": "http://localhost:80",
	} {
		u, err := parseAddress(raw)
		if err != nil || originOf(u) != want {
			t.Errorf("wrong origin for %q", raw)
		}
	}
	for _, raw := range []string{"", "host", "//origin", "https://", "ftp://host", "http://host", "http://127.0.0.1.example", "http://[::]", "https://@host", "https://user:private@host", "https://host/path", "https://host/..", "https://host//", "https://host/%2e", "https://host?", "https://host?q=x", "https://host#", "https://host#part", "https://ho%73t", "https://bad\\host", "https://bad host", "https://bad\nhost", "https://[::1%25zone]", "https://[abcd]", "https://host:", "https://host:-1", "https://host:0", "https://host:65536", "https://:443", "https://-host", "https://a..b", "https://999.0.0.1", "https://a_b"} {
		if _, err := parseAddress(raw); err == nil || strings.Contains(err.Error(), "private") {
			t.Errorf("address was accepted or disclosed: %q", raw)
		}
	}
}

func TestFactoryListRefusesUnsafeAndCorruptFiles(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	row := KnownFactory{Origin: "https://north.example:443", Name: "North", ID: northID}
	if err := row.Add(nil); err != nil {
		t.Fatal(err)
	}
	path := factoryPath()
	info, err := os.Stat(path)
	if err != nil || info.Mode().Perm() != 0600 || filepath.Dir(path) != filepath.Dir(DefaultSessionPath()) {
		t.Fatal("expected a private file beside sessions")
	}
	for _, tc := range []struct {
		mode os.FileMode
		body string
	}{
		{0644, "[]"}, {0620, "[]"}, {0600, "null"}, {0600, "[] trailing"}, {0600, "[{}]"}, {0600, `[{"origin":"private"}]`},
	} {
		if err := os.WriteFile(path, []byte(tc.body), 0600); err != nil {
			t.Fatal(err)
		}
		if err := os.Chmod(path, tc.mode); err != nil {
			t.Fatal(err)
		}
		if _, err := KnownFactories(); err == nil || strings.Contains(err.Error(), "private") {
			t.Error("read unsafe list or disclosed contents")
		}
		if _, err := row.Remove(t.Context()); err == nil || row.Add(nil) == nil {
			t.Error("changed unsafe list")
		}
		if b, _ := os.ReadFile(path); string(b) != tc.body {
			t.Error("overwrote list")
		}
	}
}

func TestFactoryListRefusesSymlink(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	row := KnownFactory{Origin: "https://north.example:443", Name: "North", ID: northID}
	if err := row.Add(nil); err != nil {
		t.Fatal(err)
	}
	path, target := factoryPath(), factoryPath()+".target"
	if err := os.Rename(path, target); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(target, path); err != nil {
		t.Fatal(err)
	}
	if _, err := KnownFactories(); err != badList {
		t.Error("followed a symbolic link:", err)
	}
	if row.Add(nil) != badList {
		t.Error("changed a linked list")
	}
	if info, err := os.Lstat(path); err != nil || info.Mode()&os.ModeSymlink == 0 {
		t.Error("replaced the link")
	}
}

func TestFactoryListSerializesConcurrentWriters(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	var wg sync.WaitGroup
	for i := range 24 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			f := KnownFactory{Origin: fmt.Sprintf("https://north.example:%d", 9000+i), Name: "North", ID: fmt.Sprintf("45faeb50-f0db-46e7-9e94-%012d", i)}
			if err := f.Add(nil); err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	if list, err := KnownFactories(); err != nil || len(list) != 24 {
		t.Fatal("lost concurrent updates", err)
	}
}

func TestNewAddressNeverInheritsSession(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Method != "POST" || r.URL.RequestURI() != "/api/v1/auth/sign-out" ||
			r.Header.Get(sessionHeader) != "first-fixture" || r.Header.Get(operatorHeader) != "" {
			t.Error("unexpected sign-out request")
		}
		if rows, err := KnownFactories(); err != nil || len(rows) != 2 || !rows[0].SignedIn || !rows[1].SignedIn {
			t.Error("removed locally before sign-out")
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	defer server.Close()
	old := KnownFactory{Origin: server.URL, Name: "North", ID: northID}
	next := KnownFactory{Origin: "https://north.example:9443", Name: "north.example", ID: northID}
	store := FileSessionStore(DefaultSessionPath())
	if old.Add(nil) != nil || store.Save(old.Origin, "first-fixture") != nil || store.Save(next.Origin, "second-fixture") != nil {
		t.Fatal("setup failed")
	}
	if next.Add(nil) == nil || next.Add(&old) != nil {
		t.Fatal("expected an explicit address change")
	}
	list, err := KnownFactories()
	if err != nil || len(list) != 2 || !list[0].SignedIn || list[1].SignedIn {
		t.Fatal("wrong session states")
	}
	if b, _ := os.ReadFile(factoryPath()); strings.Contains(string(b), "fixture") {
		t.Error("session in list")
	}
	if next.Add(&old) == nil {
		t.Error("allowed duplicate")
	}
	if err := store.Save(next.Origin, "new-fixture"); err != nil {
		t.Fatal(err)
	}
	if failed, err := list[0].Remove(t.Context()); err != nil || failed || calls.Load() != 1 {
		t.Fatal("expected one successful sign-out before removal")
	}
	if rows, err := KnownFactories(); err != nil || len(rows) != 1 || rows[0].Origin != next.Origin {
		t.Error("expected only the new address")
	}
	if _, ok, err := store.Load(old.Origin); err != nil || ok {
		t.Error("old session survived removal")
	}
	if _, ok, err := store.Load(next.Origin); err != nil || !ok {
		t.Error("deleted unrelated session")
	}
}

func TestRemovalPreservesConcurrentChanges(t *testing.T) {
	for _, change := range []string{"before confirmation", "during request", "changed entry"} {
		t.Run(change, func(t *testing.T) {
			t.Setenv("XDG_CONFIG_HOME", t.TempDir())
			store := FileSessionStore(DefaultSessionPath())
			var calls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				if change == "changed entry" {
					if err := editFactories(func(list *[]KnownFactory) error {
						(*list)[0].ID = "536d0825-ffd2-400e-8aa1-a8efe1451cc5"
						return nil
					}); err != nil {
						t.Error(err)
					}
				} else if err := store.Save("http://"+r.Host, "replacement"); err != nil {
					t.Error(err)
				}
			}))
			defer server.Close()
			row := KnownFactory{Origin: server.URL, ID: northID, Name: "North"}
			if row.Add(nil) != nil || store.Save(row.Origin, "original") != nil {
				t.Fatal("setup failed")
			}
			rows, err := KnownFactories()
			if err != nil || len(rows) != 1 {
				t.Fatal("missing factory")
			}
			if change == "before confirmation" && store.Save(row.Origin, "replacement") != nil {
				t.Fatal("cannot replace session")
			}
			if failed, err := rows[0].Remove(t.Context()); failed || err != listChanged {
				t.Fatal("did not detect a concurrent change")
			}
			rows, err = KnownFactories()
			if err != nil || len(rows) != 1 || !rows[0].SignedIn {
				t.Fatal("lost the changed entry or session")
			}
			if change == "before confirmation" && calls.Load() != 0 {
				t.Error("sent a request for a stale selection")
			}
		})
	}
}

func TestProbeUsesOnlyPublicStatusAndOpeningChecksIdentity(t *testing.T) {
	t.Setenv("XDG_CONFIG_HOME", t.TempDir())
	ctx := context.Background()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "GET" || r.URL.RequestURI() != statusPath || r.Header.Get(sessionHeader) != "" || r.Header.Get(operatorHeader) != "" {
			t.Error("unexpected request")
		}
		fmt.Fprintf(w, `{"instance_id":%q,"signin_enabled":true}`, northID)
	}))
	defer server.Close()
	if err := FileSessionStore(DefaultSessionPath()).Save(server.URL, "fixture"); err != nil {
		t.Fatal(err)
	}
	row, err := ProbeFactory(ctx, server.URL)
	if err != nil || row.ID != northID {
		t.Fatal("invalid probe", err)
	}
	if list, _ := KnownFactories(); len(list) != 0 {
		t.Error("saved before confirmation")
	}
	row.ID = "abcdabcd-abcd-4abc-8abc-abcdabcdabcd"
	if _, err := row.Open(ctx); err == nil {
		t.Error("opened a different factory")
	}
}
