// The guard of the library's own buffer: it runs only with a state folder that a person marked
// for a test account before anything else was in it.
package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
)

const (
	markFile     = "test-account"
	testSentence = "This folder is for a test account only."
)

var typed io.Reader = os.Stdin // tests replace it

// makeTestFolder marks a new or empty folder, after the person typed the sentence.
func makeTestFolder(dir string) error {
	dir, err := privateFolder(dir)
	if err != nil {
		return err
	}
	if entries, err := os.ReadDir(dir); err != nil || len(entries) > 0 {
		return errors.New("only a new or empty folder can be marked for a test account")
	}
	fmt.Printf("Type this sentence to mark the folder: %s\n", testSentence)
	line, _ := bufio.NewReader(typed).ReadString('\n')
	if strings.TrimRight(line, "\r\n") != testSentence {
		return errors.New("the sentence differs: nothing was marked")
	}
	s, err := open(dir, false)
	if err != nil {
		return err
	}
	defer s.file.Close()
	defer s.receiver.file.Close()
	// The first record shows that the mark is older than every run here.
	if err := s.write(record{Event: "test_folder"}); err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(dir, markFile), []byte(testSentence+"\n"), 0o400)
}

// testFolder refuses a folder without the mark. It reads only, before the library opens.
func testFolder(dir string) error {
	mark, err := os.ReadFile(filepath.Join(dir, markFile))
	if err != nil || string(mark) != testSentence+"\n" {
		return errors.New("-event-buffer needs a folder from -new-test-folder: no readable mark")
	}
	data, err := os.ReadFile(filepath.Join(dir, resultFile))
	first, _, _ := strings.Cut(string(data), "\n")
	var r record
	if err != nil || json.Unmarshal([]byte(first), &r) != nil || r.Event != "test_folder" {
		return errors.New("-event-buffer needs a folder from -new-test-folder: it was used before the mark")
	}
	return nil
}
