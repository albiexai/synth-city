package githubissue

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"strings"

	"synth.local/client/internal/termtext"
)

// A PullFile is one changed file of a pull request, as terminal-safe text. HasPatch is false for
// a file that GitHub sends with no diff, such as a binary file or one that is too big.
type PullFile struct {
	Path, Status         string
	Additions, Deletions int
	Patch                string
	HasPatch             bool
}

// PullFiles is the first page of a pull request's files. More says that there are more files than
// the page holds. Total, TotalAdditions and TotalDeletions are for the whole pull request. When
// there is no more, they are the numbers of the files read.
type PullFiles struct {
	Files                          []PullFile
	Total                          int
	TotalAdditions, TotalDeletions int
	More                           bool
}

// ErrTooLarge says GitHub's answer was over 1 MiB, so the files are not shown.
var ErrTooLarge = errors.New("too large to show here")

const maxPullFiles = 100

// ReadPullFiles fetches the files of a pull request, at most 100, from the fixed GitHub REST origin.
func ReadPullFiles(ctx context.Context, owner, repo string, pr int64) (PullFiles, error) {
	return readPullFiles(ctx, owner, repo, pr, nil)
}

func readPullFiles(ctx context.Context, owner, repo string, pr int64, transport http.RoundTripper) (PullFiles, error) {
	if !ValidRef(owner, repo, pr) {
		return PullFiles{}, errors.New("no valid GitHub pull request reference for this item")
	}
	invalid := errors.New("invalid GitHub pull request response")
	base := "/repos/" + owner + "/" + repo + "/pulls/" + strconv.FormatInt(pr, 10)
	raw, header, err := getPath(ctx, base+"/files?per_page="+strconv.Itoa(maxPullFiles), transport)
	if errors.Is(err, errTooBig) {
		return PullFiles{}, ErrTooLarge
	}
	if err != nil {
		return PullFiles{}, err
	}
	var wire []struct {
		Filename, Status     string
		Additions, Deletions int
		Patch                string
	}
	if json.Unmarshal(raw, &wire) != nil || len(wire) > maxPullFiles {
		return PullFiles{}, invalid
	}
	result := PullFiles{Total: len(wire)}
	for _, f := range wire {
		path := strings.TrimSpace(termtext.Line(f.Filename))
		if path == "" || f.Additions < 0 || f.Deletions < 0 {
			return PullFiles{}, invalid
		}
		// A patch that is blank once cleaned is no patch: the caller shows "no diff", not an empty area.
		patch := termtext.Markdown(f.Patch)
		if strings.TrimSpace(patch) == "" {
			patch = ""
		}
		result.TotalAdditions += f.Additions
		result.TotalDeletions += f.Deletions
		result.Files = append(result.Files, PullFile{
			Path: path, Status: strings.TrimSpace(termtext.Line(f.Status)),
			Additions: f.Additions, Deletions: f.Deletions,
			Patch: patch, HasPatch: patch != "",
		})
	}
	for _, link := range header.Values("Link") {
		if nextLink.MatchString(link) {
			result.More = true
			break
		}
	}
	if !result.More {
		return result, nil
	}
	// The page is full: ask the pull request how many files it has.
	raw, _, err = getPath(ctx, base, transport)
	if errors.Is(err, errTooBig) {
		return PullFiles{}, ErrTooLarge
	}
	if err != nil {
		return PullFiles{}, err
	}
	var info struct {
		ChangedFiles int `json:"changed_files"`
		Additions    int
		Deletions    int
	}
	if json.Unmarshal(raw, &info) != nil || info.ChangedFiles < len(result.Files) || info.Additions < result.TotalAdditions || info.Deletions < result.TotalDeletions {
		return PullFiles{}, invalid
	}
	result.Total, result.TotalAdditions, result.TotalDeletions = info.ChangedFiles, info.Additions, info.Deletions
	return result, nil
}
