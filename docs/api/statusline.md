# Status Line API

Configure the Claude Code terminal status bar.

## Authentication and Scope

- **Router guard (`SETTINGS_WRITES`):** All write methods (`PUT`, `POST` — including `POST /api/v1/statusline/preview`) require `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env`; read methods (`GET`) stay open.
- **Controller home only:** Reads and writes the controller user's `~/.claude/settings.json` and `~/.claude/statusline.sh`; this router does not use `X-Harness-Scope-User`.

## Endpoints

### Get Config

```http
GET /api/v1/statusline
```

**Response:**

```json
{
  "type": "command",
  "command": "/home/user/.claude/statusline.sh",
  "padding": 0,
  "enabled": true,
  "script_content": "#!/usr/bin/env bash\n..."
}
```

### Update Config

```http
PUT /api/v1/statusline
```

```json
{ "enabled": true, "padding": 0 }
```

Setting `"enabled": false` removes the `statusLine` key from `~/.claude/settings.json`.

### Get Presets

```http
GET /api/v1/statusline/presets
```

### Apply Preset

```http
POST /api/v1/statusline/apply-preset/{preset_id}
```

### Save Custom Script

```http
POST /api/v1/statusline/script?script_content={url_encoded_script}
```

`script_content` is a required **query parameter** (a raw request body without the `script_content` query parameter returns `422`). Saves the script to `~/.claude/statusline.sh`, marks it executable, and enables `statusLine` in `~/.claude/settings.json`.

### Preview Script

```http
POST /api/v1/statusline/preview
```

```json
{ "script": "#!/usr/bin/env bash\necho 'test'" }
```

### Check Node.js

```http
GET /api/v1/statusline/check-nodejs
```

Returns `{ "available": true, "version": "v20.10.0" }`.

### Get Powerline Presets

```http
GET /api/v1/statusline/powerline-presets
```

### Apply Powerline Preset

```http
POST /api/v1/statusline/apply-powerline/{preset_id}
```
