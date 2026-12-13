# Usage API

Query Claude Code token usage, estimated costs, and 5-hour billing blocks.

## Authentication and Scope

With sign-in off, the Director key (`X-Synth-City-Operator-Token`) satisfies Admin, Team Director and Settings authority, and reads need no credential unless this page says otherwise. With sign-in on, see the [v4.5 API authority inventory](/api/v4.5-authority).

- **Router guard (`SCOPED_ROUTE_GUARD`):** All read methods (`GET`) stay open with sign-in off; with sign-in on they need an admin. `POST /api/v1/usage/cache/invalidate` needs Settings authority: `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env` (with sign-in on, a signed-in admin or the emergency key).
- **Harness scope (`X-Harness-Scope-User`):** All routes follow `X-Harness-Scope-User` (defaulting to `HARNESS_AGENT_USER` when set).

## Endpoints

### Get Summary

```http
GET /api/v1/usage/summary?project_path={path}
```

Returns overall usage statistics.

### Get Daily Usage

```http
GET /api/v1/usage/daily?project_path={path}&start_date={date}&end_date={date}
```

Returns daily breakdown of token usage and costs.

### Get Session Usage

```http
GET /api/v1/usage/sessions?project_path={path}&limit={n}
```

Returns per-session usage data (`limit`: 1–500, default 50).

### Get Monthly Usage

```http
GET /api/v1/usage/monthly?project_path={path}&start_month={month}&end_month={month}
```

Returns monthly aggregated usage.

### Get Billing Blocks

```http
GET /api/v1/usage/blocks?project_path={path}&recent={bool}&active={bool}
```

Returns 5-hour billing block data.

### Export Usage

```http
GET /api/v1/usage/export?dataset={dataset}&format={format}&project_path={path}
```

Downloads usage data as an attachment (`Content-Disposition: attachment; filename="claude-usage-{dataset}-{YYYY-MM-DD}.{format}"` using the UTC date).

- `dataset`: `summary`, `daily` (default), `sessions` (up to 500 sessions), `monthly`, or `blocks` (`400` for any other value).
- `format`: `json` (default, `application/json`) or `csv` (`text/csv`, flattening list fields; `400` for any other value).
- `project_path`: optional project directory filter.

### Invalidate Cache

```http
POST /api/v1/usage/cache/invalidate?cache_type={type}&project_path={path}
```

Forces re-computation of the backend SQLite usage cache (5-minute TTL). Requires Settings authority: `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured, or a signed-in admin with sign-in on.
