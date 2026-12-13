# Output Styles API

Manage custom Claude Code output formatting styles.

## Authentication and Scope

- **Router guard (`SCOPED_ROUTE_GUARD`):** All write methods (`POST`, `PUT`, `DELETE`) need Settings authority. With sign-in off, they require `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env`, and read methods (`GET`) stay open. With sign-in on, writes need a signed-in admin or the emergency key, and reads need an admin.
- **Harness scope (`X-Harness-Scope-User`):** User-scope styles follow `X-Harness-Scope-User` (defaulting to `HARNESS_AGENT_USER` when set).

## Endpoints

### List Styles

```http
GET /api/v1/output-styles?project_path={path}
```

**Response:**

```json
{
  "output_styles": [
    {
      "name": "concise",
      "scope": "user",
      "description": "Short, direct responses",
      "keep_coding_instructions": true,
      "content": "Be concise and direct..."
    }
  ]
}
```

### Get Style

```http
GET /api/v1/output-styles/{scope}/{name}?project_path={path}
```

### Create Style

```http
POST /api/v1/output-styles?project_path={path}
```

```json
{
  "name": "concise",
  "scope": "user",
  "description": "Short responses",
  "keep_coding_instructions": true,
  "content": "Be concise and direct."
}
```

### Update Style

```http
PUT /api/v1/output-styles/{scope}/{name}?project_path={path}
```

### Delete Style

```http
DELETE /api/v1/output-styles/{scope}/{name}?project_path={path}
```
