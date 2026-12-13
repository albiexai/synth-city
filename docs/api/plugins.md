# Plugins API

Manage Claude Code plugin installation, marketplace browsing, and updates.

## Authentication and Scope

- **Router guard (`SCOPED_ROUTE_GUARD`):** All write methods (`POST`, `PUT`, `DELETE`) need Settings authority. With sign-in off, they require `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env`, and read methods (`GET`) stay open. With sign-in on, writes need a signed-in admin or the emergency key, and reads need an admin.
- **Harness scope (`X-Harness-Scope-User`):** File-based reads and `enabledPlugins` toggles follow `X-Harness-Scope-User` (defaulting to `HARNESS_AGENT_USER` when set). Claude CLI subprocess calls (`install`, `update`, marketplace add/update/remove) execute as the controller user in the controller's home directory.

## Installed Plugins

### List Plugins

```http
GET /api/v1/plugins?project_path={path}
```

### Get Plugin

```http
GET /api/v1/plugins/{name}?project_path={path}
```

### Install Plugin

```http
POST /api/v1/plugins/install
```

```json
{
  "name": "my-plugin",
  "marketplace_name": "official",
  "scope": "user"
}
```

*(Note: `POST /api/v1/plugins/install` delegates scope handling directly to `claude plugin install <name>`.)*

### Toggle Plugin

```http
POST /api/v1/plugins/{name}/toggle
```

```json
{ "enabled": true, "source": "local" }
```

### Uninstall Plugin

```http
DELETE /api/v1/plugins/{name}?project_path={path}
```

### Check Updates

```http
GET /api/v1/plugins/updates
```

### Update Plugin

```http
POST /api/v1/plugins/{name}/update
```

### Update All

```http
POST /api/v1/plugins/update-all
```

## Marketplaces

### List Marketplaces

```http
GET /api/v1/plugins/marketplaces
```

### Add Marketplace

```http
POST /api/v1/plugins/marketplaces
```

```json
{ "input": "owner/repo" }
```

### Remove Marketplace

```http
DELETE /api/v1/plugins/marketplaces/{name}
```

### Browse Marketplace

```http
GET /api/v1/plugins/marketplace/{name}/browse
```

### Get Marketplace Plugin

```http
GET /api/v1/plugins/marketplace/{marketplace_name}/plugin/{plugin_name}
```

### Update Marketplace

```http
POST /api/v1/plugins/marketplace/{name}/update
```

Runs `claude plugin marketplace update` (as the controller user) to fetch the latest catalog from the marketplace repository. Returns `400` if the CLI command fails.

### Set Marketplace Auto-Update

```http
PUT /api/v1/plugins/marketplace/{name}/auto-update
```

```json
{ "enabled": true }
```

Saves the auto-update preference for the named marketplace (`enabled` defaults to `false`). Returns `{"success": true, "name": "...", "auto_update": bool}`.

### Get All Available

```http
GET /api/v1/plugins/available
```
