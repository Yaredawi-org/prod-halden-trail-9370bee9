# Halden Trail Policy Engine (prod-halden-trail-9370bee9 v1)

## Summary
Deterministic, stdlib-only Python policy engine for Halden Trail equipment loans, hardware approvals, and overdue notifications. Implements rules R001–R004 with virtual-time semantics, idempotency enforcement, and approval workflows.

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
    ├── app.py          # Main entrypoint (stdio JSON-RPC)
    └── mold.json       # Injected by harness (policy config)
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON state file for persistence across restarts and blue-green swaps. If unset, state is kept in-memory only.

## Wire Protocol: `stdio_jsonrpc_v1`
- **stdin**: Newline-delimited JSON requests (`health`, `deliver`).
- **stdout**: Single-line JSON-RPC responses (flushed after each write).
- **stderr**: Debug logs only.

### `health`
```json
{"id":"h1","method":"health","params":{}}
```
Response: `{"id":"h1","result":{"ok":true,"version":"v1"}}`

### `deliver`
```json
{"id":"d1","method":"deliver","params":{"kind":"ticket.created","virtual_now":"2026-12-18T09:00:00Z","payload":{"ticket_id":"T1","subject":"Equipment loan","message":"Please loan me a laptop","requester_id":"U1","item_id":"laptop-001"}}}
```
Response: `{"id":"d1","result":{"status":"handled|deferred|rejected","summary":"... (R001) under v1"}}`

## Supported `event_kinds`
- `ticket.created` — General ticket intake (loans, hardware, refunds, other)
- `approval.decided` — Approval decision callbacks
- `schedule.overdue_check` — Daily scheduled overdue scan
- `loan_overdue_check` — Alias for overdue scan
- `hardware_approval_request` — Structured hardware request
- `refund_request` — Refund intake (not handled in v1)
- `policy_config_reload` — Config reload notification

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | ✅ | Reply to a ticket |
| `helpdesk_note` | ✅ | Add internal note |
| `helpdesk_set_status` | ✅ | Change ticket status |
| `assets_assign_loan` | ✅ | Assign equipment loan |
| `loans_list_active` | ❌ | List active loans |
| `teamchat_request_approval` | ✅ | Request approval in channel |
| `teamchat_post` | ✅ | Post notification to channel |

## Rules
| Rule | Title | Description |
|------|-------|-------------|
| R001 | Standard Equipment Loan Period | All standard equipment loans must be returned within 14 calendar days from assignment. |
| R002 | Daily Overdue Check | Run schedule.overdue_check daily using the provided virtual_now timestamp to flag overdue loans and post notifications to #it-ops. |
| R003 | Hardware Request Approval Threshold | Any hardware request exceeding $300 requires explicit approval in #it-ops before provisioning. |
| R004 | Idempotency Key Enforcement | Every mutating API call must include a unique idempotency_key to prevent duplicate processing. |

## Policy Parameters (from `mold.json`)
- `standard_window_days` / `window_days`: 14
- `late_window_days`: 60
- `defect_window_days`: 365
- `approval_limit_usd`: 300.0
- `thresholds.hardware_approval_usd`: 300
- `thresholds.loan_period_days`: 14
- `channels.overdue_notification`: `#it-ops`
- `channels.hardware_approval`: `#it-ops`
- `reply_signature.require_idempotency_key`: true
- `idempotency_required`: true
- `test_mode_only`: true
