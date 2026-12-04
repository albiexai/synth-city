package factory

import (
	"errors"
	"os"
)

var errNoCredential = errors.New("controller credential required")

// A source supplies one HTTP header per authenticated controller request. An empty
// value means no credential. A per-user session source can replace this one in New
// when device sign-in is available; sources do not choose destinations or send requests.
type credentialSource func() (header, value string)

func environmentCredential() (string, string) {
	return "X-Synth-City-Operator-Token", os.Getenv("SYNTH_CITY_OPERATOR_TOKEN")
}
