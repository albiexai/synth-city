# Usage API

Query Claude Code token usage, estimated costs, and 5-hour billing blocks.

## Authentication and Scope

- **Router guard (`SCOPED_SETTINGS`):** All read methods (`GET`) stay open; `POST /api/v1/usage/cache/invalidate` requires `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured in `backend/.env`.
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

### Invalidate Cache

```http
POST /api/v1/usage/cache/invalidate?cache_type={type}&project_path={path}
```

Forces re-computation of the backend SQLite usage cache (5-minute TTL). Requires `X-Synth-City-Operator-Token` when `OPERATOR_TOKEN` is configured.
