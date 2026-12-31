package main

import (
	"context"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

// files is each file of a folder with its content.
func files(t *testing.T, dir string) map[string]string {
	t.Helper()
	all := map[string]string{}
	err := filepath.WalkDir(dir, func(path string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		data, err := os.ReadFile(path)
		all[path] = string(data)
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	return all
}

// Guard: the library's buffer runs only with a folder that was marked before anything else.
func TestEventBufferNeedsATestFolder(t *testing.T) {
	opened, saved := 0, openReal
	defer func() { openReal = saved }()
	openReal = func(context.Context, *spike, bool) (library, error) {
		opened++
		return nil, errors.New("opened")
	}
	refused := func(name, dir, want string, args ...string) {
		t.Helper()
		before := files(t, dir)
		err := run(context.Background(), append([]string{"-state", dir}, args...))
		if err == nil || !strings.Contains(err.Error(), want) || opened != 0 || !reflect.DeepEqual(before, files(t, dir)) {
			t.Errorf("%s: %v, library opened %d times, or the folder changed", name, err, opened)
		}
	}
	mark := func(dir, text string) string {
		if err := os.WriteFile(filepath.Join(dir, markFile), []byte(text), 0o600); err != nil {
			t.Fatal(err)
		}
		return dir
	}
	unreadable := t.TempDir()
	if err := os.Mkdir(filepath.Join(unreadable, markFile), 0o700); err != nil {
		t.Fatal(err)
	}
	used := t.TempDir()
	if err := run(context.Background(), []string{"-dry", "-state", used}); err != nil {
		t.Fatal(err)
	}
	for _, dry := range [][]string{nil, {"-dry"}} {
		args := append(dry, "-event-buffer")
		refused("no mark", t.TempDir(), "no readable mark", args...)
		refused("unreadable mark", unreadable, "no readable mark", args...)
		refused("another text", mark(t.TempDir(), "yes\n"), "no readable mark", args...)
		refused("a mark alone", mark(t.TempDir(), testSentence+"\n"), "used before the mark", args...)
	}
	typed = strings.NewReader(testSentence + "\n")
	refused("a used folder", used, "new or empty", "-new-test-folder")
	refused("a mark added to a used folder", mark(used, testSentence+"\n"), "used before the mark", "-event-buffer")
	linkedBefore := linked(t, t.TempDir())
	refused("a linked folder", linkedBefore, "new or empty", "-new-test-folder")
	wrong := t.TempDir()
	typed = strings.NewReader("yes\n")
	refused("another sentence", wrong, "nothing was marked", "-new-test-folder")

	dir := marked(t, t.TempDir())
	typed = strings.NewReader(testSentence + "\n")
	refused("a second mark", dir, "new or empty", "-new-test-folder")
	refused("an own number", dir, "for test accounts only", "-own", "-event-buffer")
	refused("an own store without -own", t.TempDir(), "needs -own", "-own-store")
	refused("a kill point without a buffer", t.TempDir(), "needs a buffer", "-kill", "after-commit")
	if err := run(context.Background(), []string{"-dry", "-state", dir, "-event-buffer", "-send", "1", "-every", "0"}); err != nil {
		t.Fatal(err)
	}
	if got := files(t, dir)[filepath.Join(dir, resultFile)]; !strings.Contains(got, `"receiver":"stored"`) {
		t.Errorf("a marked folder:\n%s", got)
	}
}
