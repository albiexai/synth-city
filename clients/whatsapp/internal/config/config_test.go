package config

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// stateFolder makes a private folder that holds every state file.
func stateFolder(t *testing.T) string {
	t.Helper()
	dir := filepath.Join(t.TempDir(), "state")
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	for _, name := range Files {
		if err := os.WriteFile(filepath.Join(dir, name), nil, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	if err := Check(dir, os.Geteuid()); err != nil {
		t.Fatalf("a private folder is refused: %v", err)
	}
	return dir
}

func chmod(t *testing.T, path string, mode os.FileMode) {
	t.Helper()
	if err := os.Chmod(path, mode); err != nil {
		t.Fatal(err)
	}
}

func refused(t *testing.T, dir, what string) {
	t.Helper()
	if Check(dir, os.Geteuid()) == nil {
		t.Errorf("%s is accepted", what)
	}
}

func TestStateFolderOrder(t *testing.T) {
	for name, c := range map[string]struct{ state, xdg, home, want string }{
		"service manager":          {"/var/lib/synth-whatsapp/", "/x", "/h", "/var/lib/synth-whatsapp"},
		"XDG":                      {"", "/x", "/h", "/x/synth-whatsapp"},
		"home":                     {"", "", "/h", "/h/.local/state/synth-whatsapp"},
		"relative XDG is ignored":  {"", "x", "/h", "/h/.local/state/synth-whatsapp"},
		"relative service manager": {"x", "/x", "/h", ""},
		"no home":                  {"", "", "", ""},
	} {
		env := map[string]string{"STATE_DIRECTORY": c.state, "XDG_STATE_HOME": c.xdg}
		got, err := Dir(func(key string) string { return env[key] }, c.home)
		if got != c.want || (err != nil) != (c.want == "") {
			t.Errorf("%s: Dir = %q, %v; want %q", name, got, err, c.want)
		}
	}
}

func TestPrepareMakesAPrivateFolder(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "parent", "state")
	if err := Prepare(dir, os.Geteuid()); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(dir)
	if err != nil || info.Mode().Perm() != 0o700 {
		t.Fatalf("new folder: %v, %v; want mode 0700", info, err)
	}
}

func TestRefusesWideModes(t *testing.T) {
	for _, mode := range []os.FileMode{0o750, 0o705, 0o710, 0o701} {
		dir := stateFolder(t)
		chmod(t, dir, mode)
		refused(t, dir, "a folder with mode "+mode.String())
	}
	for _, name := range Files {
		for _, mode := range []os.FileMode{0o640, 0o604, 0o620, 0o700} {
			dir := stateFolder(t)
			chmod(t, filepath.Join(dir, name), mode)
			refused(t, dir, name+" with mode "+mode.String())
		}
	}
}

func TestRefusesSymlink(t *testing.T) {
	dir := stateFolder(t)
	link := filepath.Join(t.TempDir(), "link")
	if err := os.Symlink(dir, link); err != nil {
		t.Fatal(err)
	}
	refused(t, link, "a link to the folder")
	refused(t, link+"/", "a link to the folder with a trailing slash")

	for _, name := range Files {
		for what, target := range map[string]string{
			"a link to a private file": filepath.Join(stateFolder(t), name),
			"a link to nothing":        filepath.Join(t.TempDir(), "missing"),
		} {
			dir := stateFolder(t)
			path := filepath.Join(dir, name)
			if err := os.Remove(path); err != nil {
				t.Fatal(err)
			}
			if err := os.Symlink(target, path); err != nil {
				t.Fatal(err)
			}
			refused(t, dir, name+" as "+what)
		}
	}
}

// A test cannot give a file to another user, so it asks as another user.
func TestRefusesAnotherOwner(t *testing.T) {
	dir := stateFolder(t)
	other := os.Geteuid() + 1
	if Check(dir, other) == nil {
		t.Error("a folder of another owner is accepted")
	}
	if private(filepath.Join(dir, "token"), other, 0) == nil {
		t.Error("a file of another owner is accepted")
	}
}

func TestRefusesWrongType(t *testing.T) {
	file := filepath.Join(t.TempDir(), "state")
	if err := os.WriteFile(file, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	refused(t, file, "a file in place of the folder")

	dir := stateFolder(t)
	path := filepath.Join(dir, "token")
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(path, 0o700); err != nil {
		t.Fatal(err)
	}
	chmod(t, path, 0o600)
	refused(t, dir, "a folder in place of a state file")
}

func TestSaveWritesPrivateFiles(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "state")
	if err := Prepare(dir, os.Geteuid()); err != nil {
		t.Fatal(err)
	}
	// A second save replaces what the first one wrote.
	for _, token := range []string{"a-longer-first-token", "second"} {
		if err := Save(dir, Settings{Factory: "http://127.0.0.1:8000", OwnNumber: true}, token); err != nil {
			t.Fatal(err)
		}
	}
	for name, want := range map[string]string{
		"config.json": `{"factory":"http://127.0.0.1:8000","own_number":true}` + "\n",
		"token":       "second",
	} {
		data, err := os.ReadFile(filepath.Join(dir, name))
		if err != nil || string(data) != want {
			t.Errorf("%s holds %q, %v; want %q", name, data, err, want)
		}
	}
	if err := Check(dir, os.Geteuid()); err != nil {
		t.Errorf("the saved files are not private: %v", err)
	}
}

func TestFailedSaveLeavesNoOldToken(t *testing.T) {
	dir := stateFolder(t)
	save := func(factory, token string) error { return Save(dir, Settings{Factory: factory}, token) }
	read := func(name string) string {
		data, _ := os.ReadFile(filepath.Join(dir, name))
		return string(data)
	}
	if err := save("http://old", "old-token"); err != nil {
		t.Fatal(err)
	}
	// The write of the token fails, after the write of the address.
	t.Cleanup(func() { writeFile = os.WriteFile })
	writeFile = func(name string, data []byte, mode os.FileMode) error {
		if filepath.Base(name) == "token" {
			return errors.New("disk full")
		}
		return os.WriteFile(name, data, mode)
	}
	err := save("http://new", "new-token")
	if address, token := read("config.json"), read("token"); err == nil || !strings.Contains(address, "http://new") || token != "" {
		t.Errorf("error %v, address %q, token %q", err, address, token)
	}
	// A token that cannot be removed stops the save before the address changes.
	// A folder with a file in it stands for such a token.
	writeFile = os.WriteFile
	if err := os.MkdirAll(filepath.Join(dir, "token", "kept"), 0o700); err != nil {
		t.Fatal(err)
	}
	err = save("http://third", "third-token")
	if address := read("config.json"); err == nil || !strings.Contains(address, "http://new") {
		t.Errorf("error %v, address %q", err, address)
	}
}

func TestRemoveDeletesOnlyItsFiles(t *testing.T) {
	dir := stateFolder(t)
	outside := filepath.Join(t.TempDir(), "outside")
	for _, path := range []string{outside, filepath.Join(dir, "session.db-journal"),
		filepath.Join(dir, "connector.db-journal"), filepath.Join(dir, "notes.txt")} {
		if err := os.WriteFile(path, nil, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	// A link in the place of a state file: the link goes and its target stays.
	token := filepath.Join(dir, "token")
	if err := os.Remove(token); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, token); err != nil {
		t.Fatal(err)
	}
	if err := Remove(dir); err != nil {
		t.Fatal(err)
	}
	left, err := os.ReadDir(dir)
	if err != nil || len(left) != 2 || left[0].Name() != lockName || left[1].Name() != "notes.txt" {
		t.Errorf("left %v, %v", left, err)
	}
	if _, err := os.Stat(outside); err != nil {
		t.Errorf("the target of a link: %v", err)
	}
}

// One file that stays does not keep the others, for example the token.
func TestRemoveGoesOnAfterAnError(t *testing.T) {
	dir := stateFolder(t)
	// A folder with a file in it cannot be removed. It takes the first name.
	first := filepath.Join(dir, made[0])
	if err := os.Remove(first); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(first, "kept"), 0o700); err != nil {
		t.Fatal(err)
	}
	err := Remove(dir)
	left, readErr := os.ReadDir(dir)
	if err == nil || readErr != nil || len(left) != 2 || left[0].Name() != made[0] || left[1].Name() != lockName {
		t.Errorf("error %v, left %v, %v", err, left, readErr)
	}
}
