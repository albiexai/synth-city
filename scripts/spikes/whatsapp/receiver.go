package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"os"
)

const receiverFile = "received.jsonl"

var errAnswerLost = errors.New("the answer of the receiver is lost")

// receiver stands where the factory will stand. It keeps the id and the kind of each message
// on the disk and refuses a repeat. The caller holds the spike's lock.
type receiver struct {
	file *os.File
	have map[string]bool
	lose int // how many answers to lose after the message is stored
	torn bool
}

type stored struct {
	ID   string `json:"id"`
	Kind string `json:"kind"`
}

func openReceiver(path string) (*receiver, error) {
	file, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR|os.O_APPEND, 0o600)
	if err != nil {
		return nil, err
	}
	data, err := os.ReadFile(path)
	if err != nil {
		file.Close()
		return nil, err
	}
	r := &receiver{file: file, have: map[string]bool{}, torn: len(data) > 0 && data[len(data)-1] != '\n'}
	for _, line := range bytes.Split(data, []byte("\n")) {
		var s stored
		if json.Unmarshal(line, &s) == nil {
			r.have[s.ID] = true // a line cut by a kill was never answered
		}
	}
	return r, nil
}

// take stores and syncs a message before it answers. repeat says that it was stored before.
func (r *receiver) take(id, kind string) (repeat bool, err error) {
	if r.have[id] {
		return true, nil
	}
	line, err := json.Marshal(stored{id, kind})
	if err != nil {
		return false, err
	}
	line = append(line, '\n')
	if r.torn {
		line = append([]byte("\n"), line...)
	}
	_, err = r.file.Write(line)
	if r.torn = err != nil; err != nil {
		return false, err
	}
	if err := r.file.Sync(); err != nil {
		return false, err
	}
	r.have[id] = true
	if r.lose > 0 {
		r.lose--
		return false, errAnswerLost
	}
	return false, nil
}
