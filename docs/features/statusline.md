# Status Line

Customize the bottom status bar in Claude Code with presets, powerline themes, or custom scripts at **Harnesses → Claude Code → Status line** (`/harnesses/claude-code/statusline`). This native page is Claude Code only.

## Overview

The Status Line page lets you configure what Claude Code displays at the bottom of the terminal. Choose from built-in bash presets, powerline themes, or a custom bash script.

## How to Use

### Enable/Disable

Toggle the status line on or off with the switch at the top of the page. Enabling writes the `statusLine` object into `~/.claude/settings.json`; disabling removes the `statusLine` key from `~/.claude/settings.json`.

### Presets

Four built-in bash presets are available:

| Preset | Shows |
|--------|-------|
| **Simple** | Model name and current directory |
| **Git Aware** | Model, directory, and current git branch |
| **Minimal** | Model name only |
| **Full Context** | Model, directory, git branch, and context window percentage |

Click **Preview** to run the script against mock JSON data before applying. Click **Apply** to write `~/.claude/statusline.sh` and activate it.

### Powerline Themes

Six powerline presets with styled separators and colors:

- **Dark Powerline** / **Light Powerline** / **Nord Minimal** / **Tokyo Night** / **Rose Pine Capsule** / **Gruvbox Minimal**

::: info
Powerline themes require Node.js 18+ (they configure `npx -y @owloops/claude-powerline@latest`).
:::

### Custom Script

Expand the **Custom Script** section to write a bash script that reads JSON context from stdin:

```bash
#!/usr/bin/env bash
input=$(cat)
model=$(echo "$input" | jq -r '.model.display_name // "unknown"')
dir=$(echo "$input" | jq -r '.workspace.current_dir // "~"' | sed "s|^$HOME|~|")
used=$(echo "$input" | jq -r '.context_window.used // 0')
max=$(echo "$input" | jq -r '.context_window.max // 0')
echo "[$model] $dir (${used}/${max})"
```

The JSON context on stdin provides nested fields such as `.model.display_name`, `.workspace.current_dir`, and `.context_window` (`used` and `max`). Presets that display a git branch query `git branch --show-current` directly from the working directory.

### Padding

Set the padding value (`0` = flush to edge, empty = default spacing) in the Configuration section.

## Configuration and Access

When enabled, status line settings are stored in the controller user's `~/.claude/settings.json` under the `statusLine` key (there is no `enabled` boolean inside `statusLine`; presence of the key enables it):

```json
{
  "statusLine": {
    "type": "command",
    "command": "/home/user/.claude/statusline.sh",
    "padding": 0
  }
}
```

Custom and built-in preset scripts are saved to `~/.claude/statusline.sh` and marked executable automatically.

- **Director key:** Because status line commands execute on the host, all write operations (`PUT /api/v1/statusline`, applying presets/powerline themes, saving custom scripts, and running script previews) require the Director key (`X-Synth-City-Operator-Token`) whenever one is configured. With sign-in on, a signed-in admin or the emergency key can make these changes.
- **Controller home only:** Status Line reads and writes the controller user's `~/.claude/settings.json` and `~/.claude/statusline.sh`; it does not follow `X-Harness-Scope-User`.

## Tips

- **Preview before applying** — presets run against mock JSON input (`model.display_name`, `workspace.current_dir`, `context_window`) so you can verify formatting before saving.
- Custom scripts receive JSON on stdin — make sure `jq` is installed if your script parses JSON with it.
- Powerline themes look best in terminals with Nerd Font or Unicode box-drawing support.
