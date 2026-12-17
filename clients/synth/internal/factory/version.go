package factory

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"time"
)

// Versions holds the build label and one live observation from the controller.
type Versions struct{ TUI, Controller string }

var releaseLabel = regexp.MustCompile(`^v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))?(?:-[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?(?:\+[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?$`)

const maxLabelBytes = 64

func releaseLine(label string) (major, minor int, ok bool) {
	if len(label) > maxLabelBytes {
		return
	}
	parts := releaseLabel.FindStringSubmatch(label)
	if parts == nil {
		return
	}
	major, a := strconv.Atoi(parts[1])
	minor, b := strconv.Atoi(parts[2])
	return major, minor, a == nil && b == nil
}

func validVersion(s string) bool {
	_, _, ok := releaseLine(s)
	return ok || s == "dev"
}

func (v Versions) Supported() string {
	major, minor, ok := releaseLine(v.TUI)
	if !ok {
		return "advisory only"
	}
	if minor == 0 {
		return fmt.Sprintf("%d.0", major)
	}
	return fmt.Sprintf("%d.%d or %d.%d", major, minor-1, major, minor)
}

func (v Versions) Warning() string {
	major, minor, ok := releaseLine(v.TUI)
	other, line, known := releaseLine(v.Controller)
	if !ok || !known {
		return ""
	}
	switch {
	case other < major || other == major && line < minor-1:
		return fmt.Sprintf("Controller too old (%s). Update the controller. This TUI supports %s.", v.Controller, v.Supported())
	case other > major || other == major && line > minor:
		return fmt.Sprintf("Controller too new (%s). Update the TUI. This TUI supports %s.", v.Controller, v.Supported())
	}
	return ""
}

// CheckVersions never uses a cached label to diagnose a live response.
func (c *Client) CheckVersions(ctx context.Context, build string) Versions {
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	v := Versions{build, "Unknown"}
	session, signedIn, err := c.sessions.Load(c.origin)
	if err != nil {
		return v
	}
	for _, path := range []string{"/health", "/api/v1/auth/me"} {
		if path != "/health" && !signedIn {
			break
		}
		// An optional version read must not discard a session on a 401.
		raw, _, err := c.send(ctx, call{method: http.MethodGet, path: path, session: session})
		var fields struct {
			Controller any `json:"controller_version"`
			Version    any `json:"version"`
		}
		if err != nil || json.Unmarshal(raw, &fields) != nil {
			continue
		}
		label, _ := fields.Controller.(string)
		if path == "/health" && !validVersion(label) {
			label, _ = fields.Version.(string)
		}
		if validVersion(label) {
			v.Controller = label
			c.rememberVersion(label)
			break
		}
	}
	return v
}

// The cache stores only a validated label. Separate files isolate origins.
func (c *Client) versionPath() string {
	dir, err := os.UserCacheDir()
	if err != nil {
		return ""
	}
	return filepath.Join(dir, "synth", fmt.Sprintf("%x.version", sha256.Sum256([]byte(c.origin))))
}

func (c *Client) rememberVersion(label string) {
	path := c.versionPath()
	if path == "" || os.MkdirAll(filepath.Dir(path), 0700) != nil {
		return
	}
	f, err := os.CreateTemp(filepath.Dir(path), "version-*")
	if err != nil {
		return
	}
	defer os.Remove(f.Name())
	_, err = f.WriteString(label)
	if f.Close() == nil && err == nil {
		os.Rename(f.Name(), path)
	}
}

// LastVersion is for offline reporting only.
func (c *Client) LastVersion() string {
	f, err := os.Open(c.versionPath())
	if err != nil {
		return "Unknown"
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, maxLabelBytes+1))
	if err != nil || !validVersion(string(data)) {
		return "Unknown"
	}
	return string(data)
}
