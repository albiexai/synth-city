package factory

import "os"

// This client has no no-follow open and no directory lock for Windows.
// It refuses the read or the write. It does not continue without them.

func openNoFollow(path string) (*os.File, error) {
	if _, err := os.Lstat(path); err != nil {
		return nil, err // a missing list stays empty
	}
	return nil, noStorage
}

func lockDirectory(*os.File) error { return noStorage }
