# Frontend API contract (Lovable)

Generated from `command_center.http_api.build_routes()`; do not edit by hand. Regenerate with
`python -c "from command_center.openapi import write_docs; write_docs()"`. Machine-readable form:
`docs/openapi.json` (also served at `GET /v1/openapi.json`).

## Authentication

- Send the Supabase Auth access token: `Authorization: Bearer <access_token>` (from `supabase.auth.getSession()`).
- The server verifies the token (signature, issuer `<SUPABASE_URL>/auth/v1`, audience `authenticated`, expiry).
- Organization, roles and permissions are loaded **server-side** from membership tables. Never send
  `organization_id`, `roles`, `permissions`, `user_id` or approver fields: requests containing them are rejected
  with `422 CLIENT_SUPPLIED_AUTHORITY`. JWT custom claims are ignored for authorization.
- Users in several organizations select one with `X-Organization: <organization-slug>`; the server checks
  membership (`403` otherwise). Without it, a multi-organization user gets `422 ORGANIZATION_SELECTION_REQUIRED`.
- `GET /v1/me` returns the server-resolved identity; use it to show/hide actions (the server still enforces).

## Envelope

Every response: `{"data": ..., "meta": {"request_id": ...}, "error": null}`. Failures:
`{"data": null, "meta": {...}, "error": {"code", "message", "details"}}`. No stack traces are returned.

| Status | Codes | Meaning |
|---|---|---|
| 401 | `UNAUTHENTICATED` | Missing, malformed, expired or untrusted token: refresh the session |
| 403 | `FORBIDDEN` | Not a member, missing permission, or missing approver role |
| 404 | `NOT_FOUND` | Not found (records of other organizations are always 404) |
| 405 | `METHOD_NOT_ALLOWED` | Route exists with another method |
| 409 | `CONFLICT`, `PAYLOAD_MISMATCH` | Invalid state transition, already decided, or approval payload changed |
| 422 | `VALIDATION_FAILED`, `CLIENT_SUPPLIED_AUTHORITY`, `ORGANIZATION_SELECTION_REQUIRED` | Bad input |
| 429 | `RATE_LIMITED`, `BUDGET_EXCEEDED` | Back off; honour `Retry-After` |
| 500 | `INTERNAL_ERROR` | Unexpected error; quote `meta.request_id` to support |

## Pagination

- Offset lists: `?limit=` (1-200, default 50) and `?offset=`; `meta.pagination.next_offset` is null on the last page.
- Cursor lists (messages, events): `data.items` + `data.next_cursor`; pass it back as `after_seq` / `after`.

## Realtime

- Stream: `GET /v1/events/stream` (Server-Sent Events). Use a fetch-based EventSource client so the
  `Authorization` header can be sent (tokens in query strings are rejected). Resume with `Last-Event-ID`;
  connections close after ~25 s by design: reconnect with the last id.
- Polling fallback: `GET /v1/events?after=<cursor>`.
- Each event: `{id, event_type, timestamp, object_type, object_id, payload_summary}`. Summaries are
  allow-listed (status, titles, ids); fetch the object through its endpoint for details.

| Event | Meaning |
|---|---|
| `run.queued` | A run was created (command accepted) |
| `run.started` | A run started |
| `run.progress` | A model step completed |
| `run.tool_requested` | The agent requested a tool |
| `tool.completed` | A tool call succeeded |
| `tool.failed` | A tool call failed |
| `run.waiting_approval` | The run is paused for approval |
| `run.resumed` | The run resumed |
| `run.completed` | A run succeeded |
| `run.failed` | A run failed |
| `run.cancelled` | A run was cancelled |
| `approval.requested` | Approval required (AMBER/RED action) |
| `approval.approved` | Approved |
| `approval.rejected` | Rejected |
| `reconciliation.required` | External outcome unknown: reconcile |
| `reconciliation.completed` | Reconciled with evidence |
| `reconciliation.unresolved` | Reconciliation pending |
| `output.created` | An agent output was stored |
| `task.created` | Task created |
| `task.updated` | Task changed |
| `recommendation.created` | Recommendation proposed |
| `recommendation.updated` | Recommendation decided/changed |
| `alert.created` | Alert raised |
| `alert.acknowledged` | Alert acknowledged |
| `alert.resolved` | Alert resolved |
| `message.created` | Conversation message stored |
| `workflow.started` | Workflow started |
| `workflow.completed` | Workflow succeeded |
| `workflow.failed` | Workflow failed |

## Rate limits

Per user and organization (organization policy `rate_limits`): commands per user per minute, commands and runs
per organization per hour, approval decisions per user per minute, API requests per user per minute. Budgets
still apply to every run (`429 BUDGET_EXCEEDED`).

## Endpoints

### identity

#### `GET /v1/me`

Current user, organization, roles and permissions (server-resolved)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

### agents

#### `GET /v1/agents`

List agents

- Authentication: Bearer token
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/agents/{agent_id}`

Get agent

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/agents/{agent_id}/performance`

Agent performance (7d/30d/90d); needs performance:read

- Authentication: Bearer token
- Query: `period`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

### runs

#### `GET /v1/runs`

List runs

- Authentication: Bearer token
- Query: `agent_id`, `status`, `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/runs/{run_id}`

Get run

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/runs/{run_id}/cancel`

Cancel a run (initiator or runs:cancel)

- Authentication: Bearer token
- Realtime: `run.cancelled`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "reason": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "reason"
  ],
  "type": "object"
}
```

### commands

#### `POST /v1/commands`

Submit a command (async; returns command/run ids)

- Authentication: Bearer token
- Rate-limit category: `command`
- Realtime: `run.queued`, `run.started`, `run.completed`, `run.failed`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "attachment_ids": {
      "items": {
        "type": "string"
      },
      "type": "array"
    },
    "context_selection": {
      "type": "array"
    },
    "conversation_id": {
      "type": [
        "string",
        "null"
      ]
    },
    "idempotency_key": {
      "type": [
        "string",
        "null"
      ]
    },
    "message": {
      "minLength": 1,
      "type": "string"
    },
    "requested_agent_id": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "message",
    "requested_agent_id"
  ],
  "type": "object"
}
```

#### `GET /v1/commands/{command_id}`

Command status

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

### conversations

#### `GET /v1/conversations`

List conversations (most recent first)

- Authentication: Bearer token
- Query: `limit`
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/conversations`

Create a conversation

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "primary_agent_id": {
      "type": [
        "string",
        "null"
      ]
    },
    "title": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "title"
  ],
  "type": "object"
}
```

#### `GET /v1/conversations/{conversation_id}/messages`

Messages, chronological, cursor-paginated (after_seq)

- Authentication: Bearer token
- Query: `after_seq`, `limit`
- Pagination: cursor (`data.next_cursor`)
- Response `data`: page object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/conversations/{conversation_id}/messages`

Append an immutable user message (does not start a run)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "attachment_ids": {
      "items": {
        "type": "string"
      },
      "type": "array"
    },
    "content": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "content"
  ],
  "type": "object"
}
```

### tasks

#### `GET /v1/tasks`

List tasks

- Authentication: Bearer token
- Query: `status`, `owner`, `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/tasks`

Create a task (tasks:write)

- Authentication: Bearer token
- Realtime: `task.created`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "completion_criteria": {
      "items": {
        "type": "string"
      },
      "type": "array"
    },
    "dependencies": {
      "items": {
        "type": "string"
      },
      "type": "array"
    },
    "description": {
      "minLength": 1,
      "type": "string"
    },
    "due_date": {
      "type": [
        "string",
        "null"
      ]
    },
    "expected_output": {
      "minLength": 1,
      "type": "string"
    },
    "kpi_affected": {
      "items": {
        "type": "string"
      },
      "type": "array"
    },
    "objective": {
      "minLength": 1,
      "type": "string"
    },
    "owner": {
      "minLength": 1,
      "type": "string"
    },
    "owner_type": {
      "minLength": 1,
      "type": "string"
    },
    "priority": {
      "minLength": 1,
      "type": "string"
    },
    "risk_level": {
      "minLength": 1,
      "type": "string"
    },
    "title": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "completion_criteria",
    "description",
    "expected_output",
    "objective",
    "owner",
    "priority",
    "risk_level",
    "title"
  ],
  "type": "object"
}
```

#### `PATCH /v1/tasks/{task_id}`

Move a task through its state machine (tasks:write)

- Authentication: Bearer token
- Realtime: `task.updated`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "reason": {
      "type": [
        "string",
        "null"
      ]
    },
    "status": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "status"
  ],
  "type": "object"
}
```

### outputs

#### `GET /v1/outputs`

List outputs

- Authentication: Bearer token
- Query: `agent_id`, `kind`, `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/outputs/{output_id}`

Get output

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/outputs/{output_id}/versions`

Output versions (outputs are immutable: one version)

- Authentication: Bearer token
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/outputs/{output_id}/revision-requests`

Ask the producing agent to revise (creates a task)

- Authentication: Bearer token
- Realtime: `task.created`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "comment": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "comment"
  ],
  "type": "object"
}
```

### evaluations

#### `GET /v1/outputs/{output_id}/evaluations`

Human evaluations of an output

- Authentication: Bearer token
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/outputs/{output_id}/evaluations`

Submit a human evaluation (outputs:review); score and decision are independent

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "accuracy": {
      "maximum": 5,
      "minimum": 1,
      "type": "integer"
    },
    "actionability": {
      "maximum": 5,
      "minimum": 1,
      "type": "integer"
    },
    "business_value": {
      "maximum": 5,
      "minimum": 1,
      "type": "integer"
    },
    "comment": {
      "type": [
        "string",
        "null"
      ]
    },
    "completeness": {
      "maximum": 5,
      "minimum": 1,
      "type": "integer"
    },
    "decision": {
      "minLength": 1,
      "type": "string"
    },
    "relevance": {
      "maximum": 5,
      "minimum": 1,
      "type": "integer"
    }
  },
  "required": [
    "accuracy",
    "actionability",
    "business_value",
    "completeness",
    "decision",
    "relevance"
  ],
  "type": "object"
}
```

### approvals

#### `GET /v1/approvals`

List approvals (default PENDING)

- Authentication: Bearer token
- Query: `status`, `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/approvals/{approval_id}`

Get approval (includes the exact bound payload and payload_hash)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/approvals/{approval_id}/approve`

Approve; payload_hash must match the bound payload you reviewed

- Authentication: Bearer token
- Rate-limit category: `approval`
- Realtime: `approval.approved`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "note": {
      "type": [
        "string",
        "null"
      ]
    },
    "payload_hash": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "payload_hash"
  ],
  "type": "object"
}
```

#### `POST /v1/approvals/{approval_id}/reject`

Reject with a reason

- Authentication: Bearer token
- Rate-limit category: `approval`
- Realtime: `approval.rejected`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "reason": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "reason"
  ],
  "type": "object"
}
```

#### `POST /v1/approvals/{approval_id}/reconcile`

Reconcile an OUTCOME_UNKNOWN execution with evidence

- Authentication: Bearer token
- Rate-limit category: `approval`
- Realtime: `reconciliation.completed`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "evidence_ref": {
      "minLength": 1,
      "type": "string"
    },
    "note": {
      "minLength": 1,
      "type": "string"
    },
    "outcome": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "evidence_ref",
    "note",
    "outcome"
  ],
  "type": "object"
}
```

#### `POST /v1/approvals/{approval_id}/reexecution`

After CONFIRMED_NOT_EXECUTED: request a NEW approval for the same action

- Authentication: Bearer token
- Rate-limit category: `approval`
- Realtime: `approval.requested`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

### recommendations

#### `GET /v1/recommendations`

List recommendations

- Authentication: Bearer token
- Query: `status`, `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/recommendations/{rec_id}`

Get recommendation

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/recommendations/{rec_id}/approve`

Approve (recommendations:decide)

- Authentication: Bearer token
- Rate-limit category: `approval`
- Realtime: `recommendation.updated`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "note": {
      "type": [
        "string",
        "null"
      ]
    }
  },
  "required": [],
  "type": "object"
}
```

#### `POST /v1/recommendations/{rec_id}/reject`

Reject with a reason (recommendations:decide)

- Authentication: Bearer token
- Rate-limit category: `approval`
- Realtime: `recommendation.updated`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "reason": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "reason"
  ],
  "type": "object"
}
```

### changes

#### `POST /v1/recommendations/{rec_id}/change-requests`

Convert an approved recommendation into a change request (changes:write)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "change": {
      "minLength": 1,
      "type": "string"
    },
    "current_state": {
      "minLength": 1,
      "type": "string"
    },
    "desired_state": {
      "minLength": 1,
      "type": "string"
    },
    "estimated_cost": {
      "type": "object"
    },
    "expected_benefit": {
      "minLength": 1,
      "type": "string"
    },
    "expected_kpi_change": {
      "type": "array"
    },
    "implementation_steps": {
      "items": {
        "type": "string"
      },
      "type": "array"
    },
    "owner": {
      "minLength": 1,
      "type": "string"
    },
    "problem": {
      "minLength": 1,
      "type": "string"
    },
    "risk": {
      "minLength": 1,
      "type": "string"
    },
    "rollback_plan": {
      "minLength": 1,
      "type": "string"
    },
    "validation_method": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "change",
    "current_state",
    "desired_state",
    "expected_benefit",
    "implementation_steps",
    "owner",
    "problem",
    "risk",
    "rollback_plan",
    "validation_method"
  ],
  "type": "object"
}
```

#### `GET /v1/change-requests`

List change requests

- Authentication: Bearer token
- Query: `recommendation_id`, `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/change-requests/{change_id}`

Change request with lifecycle history and measured outcomes

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

### kpis

#### `GET /v1/kpis`

KPI definitions (version-controlled, read-only) with current value, target, variance, freshness

- Authentication: Bearer token
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/kpis/{kpi}/history`

KPI snapshot history (sourced values only)

- Authentication: Bearer token
- Query: `limit`
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

### alerts

#### `GET /v1/alerts`

List alerts

- Authentication: Bearer token
- Query: `status`, `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/alerts/{alert_id}/acknowledge`

Acknowledge (alerts:write)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `POST /v1/alerts/{alert_id}/resolve`

Resolve with a note (alerts:write)

- Authentication: Bearer token
- Realtime: `alert.resolved`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "note": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "note"
  ],
  "type": "object"
}
```

### briefs

#### `GET /v1/briefs/daily`

Daily brief for a date

- Authentication: Bearer token
- Query: `date`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/reviews/weekly`

Weekly review for a week (Monday date)

- Authentication: Bearer token
- Query: `week_start`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

### dashboards

#### `GET /v1/dashboard/executive`

Executive dashboard (one call)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/dashboard/agent/{agent_id}`

Agent dashboard (one call)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

### operations

#### `GET /v1/connectors/status`

Connector view status (operations:read)

- Authentication: Bearer token
- Response `data`: array
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/readiness`

Production readiness (operations:read)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

### realtime

#### `GET /v1/events`

Realtime events after a cursor (polling / reconnect)

- Authentication: Bearer token
- Query: `after`, `limit`
- Pagination: cursor (`data.next_cursor`)
- Response `data`: page object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

### workforce

#### `GET /v1/workforce/overview`

AI employees: status, channels and today's numbers

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/workforce/tick`

Run everything that is due now (normally automatic)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `GET /v1/workforce/messages`

Messages sent (direction=out) or received (direction=in)

- Authentication: Bearer token
- Query: `direction`, `purpose`, `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: page object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/outreach/campaigns`

Call campaigns (uploaded client lists)

- Authentication: Bearer token
- Query: `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: page object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/outreach/campaigns`

Upload a client list (.xlsx/.csv, base64) as a DRAFT campaign

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "file_base64": {
      "minLength": 1,
      "type": "string"
    },
    "file_name": {
      "minLength": 1,
      "type": "string"
    },
    "name": {
      "minLength": 1,
      "type": "string"
    },
    "pitch": {
      "type": [
        "string",
        "null"
      ]
    }
  },
  "required": [
    "file_base64",
    "file_name",
    "name"
  ],
  "type": "object"
}
```

#### `GET /v1/outreach/campaigns/{campaign_id}`

Campaign with progress

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/outreach/campaigns/{campaign_id}/approve`

Approve a campaign: calls start inside calling hours (workforce:approve)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `POST /v1/outreach/campaigns/{campaign_id}/pause`

Pause a running campaign

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `POST /v1/outreach/campaigns/{campaign_id}/resume`

Resume a paused campaign

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `POST /v1/outreach/campaigns/{campaign_id}/cancel`

Cancel a campaign

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `GET /v1/outreach/contacts`

Contacts (filter by campaign_id, status, outcome, q)

- Authentication: Bearer token
- Query: `campaign_id`, `status`, `outcome`, `q`, `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: page object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/outreach/contacts/{contact_id}`

Contact with calls, transcripts and messages

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/outreach/contacts/{contact_id}/simulate-call`

Test without a phone line: process a typed conversation like a real call

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "transcript": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "transcript"
  ],
  "type": "object"
}
```

#### `POST /v1/outreach/contacts/{contact_id}/call-now`

Place a real call to this contact now (inside calling hours, approved campaign)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `GET /v1/outreach/leads`

Interested clients handed to the telecaller

- Authentication: Bearer token
- Query: `status`, `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: page object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `PATCH /v1/outreach/leads/{contact_id}`

Update a lead (CONTACTED, WON, LOST) with a note

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "note": {
      "type": [
        "string",
        "null"
      ]
    },
    "status": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "status"
  ],
  "type": "object"
}
```

#### `POST /v1/outreach/summary`

Send today's call summary to the director now

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `GET /v1/reports/employees`

Employees (filter by team, active)

- Authentication: Bearer token
- Query: `team`, `active`, `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: page object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/reports/employees`

Add an employee

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "designation": {
      "type": [
        "string",
        "null"
      ]
    },
    "email": {
      "type": [
        "string",
        "null"
      ]
    },
    "end_date": {
      "type": [
        "string",
        "null"
      ]
    },
    "is_team_lead": {
      "type": [
        "boolean",
        "null"
      ]
    },
    "name": {
      "minLength": 1,
      "type": "string"
    },
    "phone": {
      "type": [
        "string",
        "null"
      ]
    },
    "start_date": {
      "type": [
        "string",
        "null"
      ]
    },
    "team": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "name",
    "team"
  ],
  "type": "object"
}
```

#### `POST /v1/reports/employees/import`

Import employees from .xlsx/.csv (base64); matches by phone or email

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "file_base64": {
      "minLength": 1,
      "type": "string"
    },
    "file_name": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "file_base64",
    "file_name"
  ],
  "type": "object"
}
```

#### `PATCH /v1/reports/employees/{employee_id}`

Edit an employee (role, team, dates, contact details, team lead, active, leave)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "active": {
      "type": "boolean"
    },
    "designation": {
      "type": [
        "string",
        "null"
      ]
    },
    "email": {
      "type": [
        "string",
        "null"
      ]
    },
    "end_date": {
      "type": [
        "string",
        "null"
      ]
    },
    "is_team_lead": {
      "type": "boolean"
    },
    "name": {
      "minLength": 1,
      "type": "string"
    },
    "on_leave_until": {
      "type": [
        "string",
        "null"
      ]
    },
    "phone": {
      "type": [
        "string",
        "null"
      ]
    },
    "start_date": {
      "type": [
        "string",
        "null"
      ]
    },
    "team": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [],
  "type": "object"
}
```

#### `GET /v1/reports/day`

Every employee's report status for one date (default today)

- Authentication: Bearer token
- Query: `date`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/reports/inbound`

Record a report message received outside WhatsApp/email automation (or test one)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "channel": {
      "minLength": 1,
      "type": "string"
    },
    "sender": {
      "minLength": 1,
      "type": "string"
    },
    "text": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "channel",
    "sender",
    "text"
  ],
  "type": "object"
}
```

#### `POST /v1/reports/{report_id}/excuse`

Mark a report as excused (leave)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `POST /v1/reports/requests/send`

Send today's report requests now

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `POST /v1/reports/reminders/send`

Send reminders now to everyone who has not reported today

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `POST /v1/reports/escalate`

Escalate missing reports now (default: previous working day)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "date": {
      "type": [
        "string",
        "null"
      ]
    }
  },
  "required": [],
  "type": "object"
}
```

#### `GET /v1/interns/overview`

Every intern you may see with progress score, tasks, reports and follow-through (days, team)

- Authentication: Bearer token
- Query: `days`, `team`, `left`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/interns/summary`

Progress summary of the interns you may see: printable page and Excel sheet (days, team)

- Authentication: Bearer token
- Query: `days`, `team`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/interns/waiting`

What waits for this manager: leave to decide, finished tasks to check, and who is away

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/interns/leave/{request_id}/decision`

Approve or reject a leave request

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "approve": {
      "type": "boolean"
    },
    "note": {
      "type": [
        "string",
        "null"
      ]
    }
  },
  "required": [
    "approve"
  ],
  "type": "object"
}
```

#### `POST /v1/interns/tasks/{task_id}/check`

Mark a finished task as checked

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `GET /v1/interns/{employee_id}`

One intern: metrics, tasks, reports and AI reviews

- Authentication: Bearer token
- Query: `days`
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/interns/{employee_id}/review`

Run the AI progress review for an intern now

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "days": {
      "type": [
        "integer",
        "null"
      ]
    }
  },
  "required": [],
  "type": "object"
}
```

#### `POST /v1/interns/{employee_id}/tasks`

Assign a task with a due date

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "description": {
      "type": [
        "string",
        "null"
      ]
    },
    "due_date": {
      "minLength": 1,
      "type": "string"
    },
    "title": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "due_date",
    "title"
  ],
  "type": "object"
}
```

#### `PATCH /v1/interns/tasks/{task_id}`

Edit a task (title, due date, status, note)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "description": {
      "type": [
        "string",
        "null"
      ]
    },
    "due_date": {
      "minLength": 1,
      "type": "string"
    },
    "link": {
      "type": [
        "string",
        "null"
      ]
    },
    "note": {
      "type": [
        "string",
        "null"
      ]
    },
    "status": {
      "minLength": 1,
      "type": "string"
    },
    "title": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [],
  "type": "object"
}
```

#### `GET /v1/my-work`

The signed-in intern: tasks, recent reports and today's report

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/my-work/report`

Submit today's report from the dashboard

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "blockers": {
      "type": [
        "string",
        "null"
      ]
    },
    "date": {
      "type": [
        "string",
        "null"
      ]
    },
    "done": {
      "minLength": 1,
      "type": "string"
    },
    "planned": {
      "type": [
        "string",
        "null"
      ]
    }
  },
  "required": [
    "done"
  ],
  "type": "object"
}
```

#### `PATCH /v1/my-work/tasks/{task_id}`

Update the status, note or proof link of one of my tasks

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "link": {
      "type": [
        "string",
        "null"
      ]
    },
    "note": {
      "type": [
        "string",
        "null"
      ]
    },
    "status": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [],
  "type": "object"
}
```

#### `POST /v1/my-work/tasks/seen`

These tasks have been on my screen

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "task_ids": {
      "items": {
        "type": "string"
      },
      "type": "array"
    }
  },
  "required": [
    "task_ids"
  ],
  "type": "object"
}
```

#### `POST /v1/my-work/leave`

Ask for leave

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "end_date": {
      "minLength": 1,
      "type": "string"
    },
    "reason": {
      "minLength": 1,
      "type": "string"
    },
    "start_date": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "end_date",
    "reason",
    "start_date"
  ],
  "type": "object"
}
```

#### `POST /v1/my-work/leave/{request_id}/cancel`

Take back my leave request

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `GET /v1/products/studies`

Product research studies

- Authentication: Bearer token
- Query: `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: page object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/products/studies`

Research a product: viability score, improvements, feedback, add-ons and KPIs (runs in the background)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "competitors": {
      "type": [
        "string",
        "null"
      ]
    },
    "description": {
      "minLength": 1,
      "type": "string"
    },
    "pricing": {
      "type": [
        "string",
        "null"
      ]
    },
    "product_name": {
      "minLength": 1,
      "type": "string"
    },
    "stage": {
      "type": [
        "string",
        "null"
      ]
    },
    "target_users": {
      "type": [
        "string",
        "null"
      ]
    }
  },
  "required": [
    "description",
    "product_name"
  ],
  "type": "object"
}
```

#### `GET /v1/products/studies/{study_id}`

One study

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/products/studies/{study_id}/rerun`

Run the study again

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `GET /v1/products/studies/{study_id}/document`

Printable report on the letterhead (HTML)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/legal/intakes`

New-client requirement reviews

- Authentication: Bearer token
- Query: `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: page object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/legal/intakes`

Review a new client's requirements from text or an uploaded recording/transcript (runs in the background)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "client_name": {
      "minLength": 1,
      "type": "string"
    },
    "company": {
      "type": [
        "string",
        "null"
      ]
    },
    "email": {
      "type": [
        "string",
        "null"
      ]
    },
    "file_base64": {
      "type": [
        "string",
        "null"
      ]
    },
    "file_name": {
      "type": [
        "string",
        "null"
      ]
    },
    "phone": {
      "type": [
        "string",
        "null"
      ]
    },
    "requirements_text": {
      "type": [
        "string",
        "null"
      ]
    },
    "source": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "client_name",
    "source"
  ],
  "type": "object"
}
```

#### `POST /v1/legal/intakes/call`

Have the AI call a new client to collect their requirements (workforce:approve)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "client_name": {
      "minLength": 1,
      "type": "string"
    },
    "company": {
      "type": [
        "string",
        "null"
      ]
    },
    "email": {
      "type": [
        "string",
        "null"
      ]
    },
    "phone": {
      "minLength": 1,
      "type": "string"
    },
    "requirements_text": {
      "type": [
        "string",
        "null"
      ]
    }
  },
  "required": [
    "client_name",
    "phone"
  ],
  "type": "object"
}
```

#### `GET /v1/legal/intakes/{intake_id}`

One review with its call transcript

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/legal/intakes/{intake_id}/rerun`

Run the review again

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `POST /v1/legal/intakes/{intake_id}/simulate-call`

Test without a phone line: process a typed conversation as the requirement call

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "transcript": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "transcript"
  ],
  "type": "object"
}
```

#### `GET /v1/legal/intakes/{intake_id}/document`

Printable review on the letterhead (HTML)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/ads/status`

Whether the Meta ad account is connected

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `GET /v1/ads/reviews`

Meta Ads reviews

- Authentication: Bearer token
- Query: `limit`, `offset`
- Pagination: offset (`limit`, `offset`, `meta.pagination.next_offset`)
- Response `data`: page object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/ads/reviews`

Review Meta ad results for the last 7, 14, 30 or 90 days (read only; runs in the background)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "days": {
      "type": [
        "integer",
        "null"
      ]
    }
  },
  "required": [],
  "type": "object"
}
```

#### `GET /v1/ads/reviews/{review_id}`

One Meta Ads review

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/workforce/channels/test-email`

Send one test email to check the email account (workforce:approve)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "to": {
      "minLength": 1,
      "type": "string"
    }
  },
  "required": [
    "to"
  ],
  "type": "object"
}
```

#### `GET /v1/workforce/letters/of/{employee_id}`

Letters and certificates of one intern

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/workforce/letters`

Issue a letter or certificate for an intern (see kind), or preview it as a draft

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "accept_by": {
      "type": [
        "string",
        "null"
      ]
    },
    "amount": {
      "type": [
        "string",
        "null"
      ]
    },
    "designation": {
      "type": [
        "string",
        "null"
      ]
    },
    "duties": {
      "type": [
        "string",
        "null"
      ]
    },
    "email": {
      "type": [
        "string",
        "null"
      ]
    },
    "employee_id": {
      "minLength": 1,
      "type": "string"
    },
    "end_date": {
      "type": [
        "string",
        "null"
      ]
    },
    "issued_on": {
      "type": [
        "string",
        "null"
      ]
    },
    "kind": {
      "enum": [
        "OFFER_LETTER",
        "STIPEND_LETTER",
        "CERTIFICATE",
        "EXPERIENCE",
        "RECOMMENDATION"
      ],
      "type": "string"
    },
    "name": {
      "type": [
        "string",
        "null"
      ]
    },
    "papers": {
      "type": [
        "string",
        "null"
      ]
    },
    "phone": {
      "type": [
        "string",
        "null"
      ]
    },
    "preview": {
      "type": "boolean"
    },
    "skills": {
      "type": [
        "string",
        "null"
      ]
    },
    "start_date": {
      "type": [
        "string",
        "null"
      ]
    },
    "summary": {
      "type": [
        "string",
        "null"
      ]
    },
    "team": {
      "type": [
        "string",
        "null"
      ]
    },
    "terms": {
      "type": [
        "string",
        "null"
      ]
    },
    "track": {
      "type": [
        "string",
        "null"
      ]
    },
    "work": {
      "type": [
        "string",
        "null"
      ]
    }
  },
  "required": [
    "employee_id",
    "kind"
  ],
  "type": "object"
}
```

#### `GET /v1/workforce/letters/{document_id}/document`

Print any issued document again (HTML)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/workforce/letters/{document_id}/cancel`

Cancel any issued document; its number is not used again

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {},
  "required": [],
  "type": "object"
}
```

#### `GET /v1/workforce/documents`

Issued company documents, with the standard terms

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `POST /v1/workforce/documents`

Issue a company document (see kind), or preview it as a draft

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "absentees": {
      "type": [
        "string",
        "null"
      ]
    },
    "actions": {
      "type": [
        "string",
        "null"
      ]
    },
    "amount": {
      "type": [
        "string",
        "null"
      ]
    },
    "attendees": {
      "type": [
        "string",
        "null"
      ]
    },
    "contact_name": {
      "type": [
        "string",
        "null"
      ]
    },
    "contact_title": {
      "type": [
        "string",
        "null"
      ]
    },
    "decisions": {
      "type": [
        "string",
        "null"
      ]
    },
    "due_date": {
      "type": [
        "string",
        "null"
      ]
    },
    "duration": {
      "type": [
        "string",
        "null"
      ]
    },
    "end_date": {
      "type": [
        "string",
        "null"
      ]
    },
    "gst_percent": {
      "type": [
        "string",
        "null"
      ]
    },
    "gst_type": {
      "type": [
        "string",
        "null"
      ]
    },
    "issued_on": {
      "type": [
        "string",
        "null"
      ]
    },
    "items": {
      "items": {
        "type": "object"
      },
      "type": "array"
    },
    "jurisdiction": {
      "type": [
        "string",
        "null"
      ]
    },
    "kind": {
      "enum": [
        "NDA",
        "QUOTATION",
        "INVOICE",
        "MOU",
        "RECEIPT",
        "COMPLETION",
        "MINUTES"
      ],
      "type": "string"
    },
    "meeting_date": {
      "type": [
        "string",
        "null"
      ]
    },
    "meeting_time": {
      "type": [
        "string",
        "null"
      ]
    },
    "money": {
      "type": [
        "string",
        "null"
      ]
    },
    "mutual": {
      "type": "boolean"
    },
    "next_meeting": {
      "type": [
        "string",
        "null"
      ]
    },
    "our_part": {
      "type": [
        "string",
        "null"
      ]
    },
    "paid_on": {
      "type": [
        "string",
        "null"
      ]
    },
    "party_address": {
      "type": [
        "string",
        "null"
      ]
    },
    "party_gstin": {
      "type": [
        "string",
        "null"
      ]
    },
    "party_name": {
      "type": [
        "string",
        "null"
      ]
    },
    "pay_mode": {
      "type": [
        "string",
        "null"
      ]
    },
    "payment_details": {
      "type": [
        "string",
        "null"
      ]
    },
    "payment_ref": {
      "type": [
        "string",
        "null"
      ]
    },
    "place_of_supply": {
      "type": [
        "string",
        "null"
      ]
    },
    "points": {
      "type": [
        "string",
        "null"
      ]
    },
    "preview": {
      "type": "boolean"
    },
    "purpose": {
      "type": [
        "string",
        "null"
      ]
    },
    "reference": {
      "type": [
        "string",
        "null"
      ]
    },
    "start_date": {
      "type": [
        "string",
        "null"
      ]
    },
    "subject": {
      "type": [
        "string",
        "null"
      ]
    },
    "terms": {
      "type": [
        "string",
        "null"
      ]
    },
    "their_part": {
      "type": [
        "string",
        "null"
      ]
    },
    "valid_until": {
      "type": [
        "string",
        "null"
      ]
    },
    "venue": {
      "type": [
        "string",
        "null"
      ]
    }
  },
  "required": [
    "kind"
  ],
  "type": "object"
}
```

#### `GET /v1/workforce/letterhead`

Company details printed on documents

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

#### `PUT /v1/workforce/letterhead`

Update the letterhead (name, address, logo as a data URI, signatory)

- Authentication: Bearer token
- Response `data`: object
- Errors: 401, 403, 404, 409, 422, 429, 500 (envelope above)

Request body:

```json
{
  "additionalProperties": false,
  "properties": {
    "address": {
      "type": [
        "string",
        "null"
      ]
    },
    "brand_color": {
      "type": [
        "string",
        "null"
      ]
    },
    "email": {
      "type": [
        "string",
        "null"
      ]
    },
    "gst": {
      "type": [
        "string",
        "null"
      ]
    },
    "legal_name": {
      "type": [
        "string",
        "null"
      ]
    },
    "logo_data_uri": {
      "type": [
        "string",
        "null"
      ]
    },
    "phone": {
      "type": [
        "string",
        "null"
      ]
    },
    "registration": {
      "type": [
        "string",
        "null"
      ]
    },
    "signatory_name": {
      "type": [
        "string",
        "null"
      ]
    },
    "signatory_title": {
      "type": [
        "string",
        "null"
      ]
    },
    "tagline": {
      "type": [
        "string",
        "null"
      ]
    },
    "website": {
      "type": [
        "string",
        "null"
      ]
    }
  },
  "required": [],
  "type": "object"
}
```

### health

#### `GET /health/live`

Liveness (no authentication).

#### `GET /health/ready`

Readiness: database, configuration, queue, migrations, model provider (production). 200 when ready, 503 otherwise. No authentication.

#### `GET /v1/events/stream`

Server-Sent Events stream (see Realtime).

