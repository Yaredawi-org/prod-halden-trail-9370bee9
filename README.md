# Halden Trail Policy Engine

**Product ID:** `prod-halden-trail-9370bee9`
**Version:** `v1`
**Client:** Halden Trail

## Summary
Deterministic, stdlib-only Python policy engine implementing Halden Trail's equipment loan, hardware approval, refund, and overdue notification rules. Reads `src/mold.json` for configuration, persists state via `RUNTIME_STATE_PATH` or in-memory, and communicates over `stdio_jsonrpc_v1`.

## Repository Layout
```
.
├── Makefile
├── README.md
├── CHANGELOG.md
├── .gitignore
├── .gitattributes
├── .editorconfig
├── .env.example
├── pyproject.toml
└── src/
    ├── __init__.py
    ├── app.py          # Main entrypoint
    └── mold.json       # Written by harness at build time
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON state file. If set, state is loaded before each delivery and saved atomically after. If unset, state is kept in memory across deliveries (survives multiple `deliver` calls in one process).

## Wire Protocol (`stdio_jsonrpc_v1`)
- **stdin**: Newline-delimited JSON-RPC requests (`health`, `deliver`).
- **stdout**: Single-line JSON-RPC responses only (flushed).
- **stderr**: Debug logs.

### `health`
```json
{"id":"h1","method":"health","params":{}}
```
Response: `{"id":"h1","result":{"ok":true,"version":"v1"}}`

### `deliver`
```json
{"id":"d1","method":"deliver","params":{"kind":"ticket.created","virtual_now":"2026-12-18T09:00:00Z","payload":{"ticket_id":"T1","subject":"Laptop loan","message":"Please loan me a MacBook Pro $2500"}}}
```
Response: `{"id":"d1","result":{"status":"deferred","summary":"Hardware request $2500.00 > $300 pending approval abc123 (R003) under v1"}}`

## Supported `event_kinds`
- `ticket.created` — General ticket intake (loans, hardware, refunds)
- `approval.decided` — Approval decisions from teamchat
- `schedule.overdue_check` — Daily scheduled overdue scan
- `loan_overdue_check` — Alias for overdue check
- `hardware_approval_request` — Explicit hardware request
- `refund_request` — Explicit refund request
- `policy_config_reload` — Reload mold.json

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply to ticket |
| `helpdesk_note` | yes | Add internal note |
| `helpdesk_set_status` | yes | Change ticket status |
| `assets_assign_loan` | yes | Assign equipment loan |
| `loans_list_active` | no | List active loans |
| `teamchat_request_approval` | yes | Request approval in channel |
| `teamchat_post` | yes | Post notification |

## Rules
| Rule | Title | Description |
|------|-------|-------------|
| R001 | Standard Equipment Loan Period | 14-day loan window |
| R002 | Daily Overdue Check | Daily scan + #it-ops notification |
| R003 | Hardware Request Approval Threshold | >$300 requires approval |
| R004 | Idempotency Key Enforcement | Unique keys for all mutating calls |

## Policy Parameters (from `mold.json`)
- `thresholds.hardware_approval_usd`: 300
- `thresholds.loan_period_days`: 14
- `approval_limit_usd`: 300.0
- `channels.hardware_approval`: `#it-ops`
- `channels.overdue_notification`: `#it-ops`
- `windows.overdue_check_schedule`: `daily`
- `idempotency_required`: true
- `test_mode_only`: true
