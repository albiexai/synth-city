# Sessions

Browse Claude Code conversation transcripts with full message details and tool use at **Harnesses → Claude Code → Sessions** (`/harnesses/claude-code/sessions`, page heading **Session Transcripts**). This native page is Claude Code only.

## Overview

The Session Transcripts page displays conversation history from Claude Code sessions stored as JSONL files. You can filter by project and browse conversations with paginated message views.

The page leaves out the conversations of Supervisors that the factory started, also for admins. See [Who can read a conversation](/features/supervisor-chat#who-can-read-a-conversation).

## How to Use

### Browsing Sessions

The session list shows recorded conversations with:

- Relative last-modified time (for example, `"2 hours ago"`)
- Message count
- Project name

Use the **Filter by Project** dropdown to show sessions from a specific project or **All Projects**.

### Viewing a Session

Click a session to open the conversation viewer (`/harnesses/claude-code/sessions/<projectFolder>/<sessionId>`). Messages are displayed in order with:

- **User messages** — prompts
- **Assistant messages** — Claude's responses with full text
- **Content blocks** — text (Markdown with syntax-highlighted fenced code), thinking, tool use, tool results, and images

Conversations are paginated (5 prompts per page) for performance.

## Configuration and Scope

Sessions are read-only. Claude Code stores transcripts as JSONL files in:

```text
~/.claude/projects/{project-folder}/*.jsonl
```

- **Caching:** Albiex Synth City caches parsed session summaries in SQLite with a **60-minute TTL** (`CACHE_TTL_MINUTES = 60`) and file-stat hash validation (`size:mtime_ns:ino`) so modified transcripts refresh automatically.
- **Harness scope:** This page does not render the **Global scope of** UI selector bar. It reads the server's default harness scope user (`HARNESS_AGENT_USER` when set, otherwise the controller) and honors `X-Harness-Scope-User` via the API or `?scope_user=` in the URL. A scope banner always indicates which directory is being read (or shows an error alert if unreadable).

## Tips

- Sessions are **read-only** — you can browse but not modify transcripts.
- The cache refreshes automatically when transcript files change on disk.
- Filter by project to quickly find conversations for a specific codebase.
