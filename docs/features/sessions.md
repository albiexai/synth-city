# Sessions

Browse Claude Code conversation transcripts with full message details and tool use at **Harnesses → Claude Code → Sessions** (`/harnesses/claude-code/sessions`, page heading **Session Transcripts**). This native page is Claude Code only.

## Overview

The Session Transcripts page displays conversation history from Claude Code sessions stored as JSONL files. You can filter by project and browse conversations with paginated message views.

## How to Use

### Browsing Sessions

The session list shows recorded conversations with:

- Session date and time
- Message count
- Project name

Use the **Filter by Project** dropdown to show sessions from a specific project or **All Projects**.

### Viewing a Session

Click a session to open the conversation viewer (`/harnesses/claude-code/sessions/<projectFolder>/<sessionId>`). Messages are displayed in order with:

- **User messages** — prompts
- **Assistant messages** — Claude's responses with full text
- **Tool calls** — tool name, arguments, and results
- **Content blocks** — code, text, thinking, images, and structured output

Conversations are paginated (5 prompts per page) for performance.

## Configuration and Scope

Sessions are read-only. Claude Code stores transcripts as JSONL files in:

```text
~/.claude/projects/{project-folder}/*.jsonl
```

- **Caching:** Albiex Synth City caches parsed session summaries in SQLite with a **60-minute TTL** (`CACHE_TTL_MINUTES = 60`) and file-stat hash validation (`size:mtime_ns:ino`) so modified transcripts refresh automatically.
- **Global scope:** Session reads follow the **Global scope of** selector (`X-Harness-Scope-User`, defaulting to `HARNESS_AGENT_USER` when set) and display a scope notice if the selected user's projects folder cannot be read.

## Tips

- Sessions are **read-only** — you can browse but not modify transcripts.
- The cache refreshes automatically when transcript files change on disk.
- Filter by project to quickly find conversations for a specific codebase.
