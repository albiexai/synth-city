package tui

import (
	"fmt"
	"os/exec"
	"runtime"

	tea "github.com/charmbracelet/bubbletea"

	"synth.local/client/internal/factory"
)

type issueLinkNotice struct {
	reader *issueReader
	text   string
}

// Both desktop actions use the same validated issue, never the Factory work ID.
func issueLink(key string, work factory.Work, reader *issueReader) tea.Cmd {
	url := fmt.Sprintf("https://github.com/%s/%s/issues/%d", work.GitHubOwner, work.GitHubRepo, work.IssueNumber)
	if key == "y" {
		return func() tea.Msg {
			if copyToClipboard(url) {
				return issueLinkNotice{reader, "Copied issue URL: " + url}
			}
			return issueLinkNotice{reader, "Clipboard unavailable: " + url}
		}
	}
	return openURL(url, reader)
}

// A pull request URL needs the same validated repository as the issue URL.
func pullURL(work factory.Work) string {
	if work.PR <= 0 {
		return ""
	}
	return fmt.Sprintf("https://github.com/%s/%s/pull/%d", work.GitHubOwner, work.GitHubRepo, work.PR)
}

func openURL(url string, reader *issueReader) tea.Cmd {
	return func() tea.Msg {
		var cmd *exec.Cmd
		switch runtime.GOOS {
		case "darwin":
			cmd = exec.Command("open", url)
		case "windows":
			cmd = exec.Command("rundll32.exe", "url.dll,FileProtocolHandler", url)
		default:
			cmd = exec.Command("xdg-open", url)
		}
		if err := cmd.Run(); err != nil {
			return issueLinkNotice{reader, "Browser unavailable: " + url}
		}
		return nil
	}
}
