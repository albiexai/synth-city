package tui

import (
	"context"
	"os"
	"os/exec"
	"runtime"
	"strings"
	"time"
)

// Run off the Tea loop. Supply just the URL on stdin, with no trailing newline.
func copyToClipboard(url string) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	defer cancel()
	write := func(name string, args ...string) bool {
		cmd := exec.CommandContext(ctx, name, args...)
		cmd.Stdin = strings.NewReader(url)
		return cmd.Run() == nil
	}
	switch runtime.GOOS {
	case "darwin":
		return write("pbcopy")
	case "windows":
		return write("clip.exe")
	default:
		if os.Getenv("WAYLAND_DISPLAY") != "" && write("wl-copy", "--type", "text/plain") {
			return true
		}
		return os.Getenv("DISPLAY") != "" && (write("xclip", "-selection", "clipboard", "-in") || write("xsel", "--clipboard", "--input"))
	}
}
