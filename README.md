# Halden Trail Equipment Loan & Approval Bot

**Product ID:** `prod-halden-trail-9370bee9`  
**Version:** `v1`  
**Client:** Halden Trail

## Summary
Deterministic policy engine for equipment loans, hardware approval thresholds, and daily overdue checks. Reads all thresholds, windows, channels, and signatures from `src/mold.json` — zero hardcoded policy values. Implements `stdio_jsonrpc_v1` over stdin/stdout for the harness.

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
    ├── app.py          # single entrypoint (stdlib only)
    └── mold.json       # written by harness at build time
```

## Build & Run
```bash
make check   # python3 -m py_compile src/app.py
make run     # python3 src/app.py
```

## Environment
- `RUNTIME_STATE_PATH` (optional): Path to JSON state file. If set, state is loaded before each delivery and saved atomically (temp + rename) after. If unset, state stays in memory across deliveries (never reset per delivery). Persists `processed_events`, `pending_approvals`, `completed_actions` across restarts and blue-green swaps.

## Wire Protocol (`stdio_jsonrpc_v1`)
- **stdin**: newline-delimited JSON requests (`health`, `deliver`).
- **stdout**: single-line JSON responses (flushed after every write).
- **stderr**: debug logs only.

### `health`
```json
{"id":"h1","method":"health","params":{}}
```
Response: `{"id":"h1","result":{"ok":true,"version":"v1"}}`

### `deliver`
```json
{"id":"d1","method":"deliver","params":{"kind":"ticket.created","virtual_now":"2026-12-18T09:00:00Z","payload":{"ticket_id":"T1","message":"..."}}}
```
Response: `{"id":"d1","result":{"status":"handled|deferred|rejected","summary":"... (R001) under v1"}}`

## Supported `event_kinds`
- `ticket.created` — equipment loan assignment, hardware requests, generic tickets
- `approval.decided` — approval decisions for hardware requests
- `schedule.overdue_check` — daily overdue loan scan
- `loan_overdue_check` — alias for overdue check
- `hardware_approval_request` — explicit hardware approval request
- `refund_request` — placeholder (policy not configured)
- `policy_config_reload` — placeholder

## Services (World Tools)
| Tool | Mutating | Purpose |
|------|----------|---------|
| `helpdesk_reply` | yes | Reply to ticket |
| `helpdesk_note` | yes | Add internal note |
| `helpdesk_set_status` | yes | Change ticket status |
| `assets_assign_loan` | yes | Assign equipment loan |
| `loans_list_active` | no | List active loans |
| `teamchat_request_approval` | yes | Request approval in channel |
| `teamchat_post` | yes | Post message to channel |

## Rules
| Rule | Description |
|------|-------------|
| R001 | Standard equipment loan period: 14 calendar days |
| R002 | Daily overdue check posts to `#it-ops` |
| R003 | Hardware requests > $300 require approval in `#it-ops` |
| R004 | Every mutating call uses unique idempotency key |

## Policy Parameters (from `src/mold.json`)
- `thresholds.hardware_approval_usd`: 300
- `thresholds.loan_period_days`: 14
- `channels.hardware_approval`: `#it-ops`
- `channels.overdue_notification`: `#it-ops`
- `approval_limit_usd`: 300.0
- `standard_window_days` / `window_days`: 14
- `late_window_days`: 60
- `defect_window_days`: 365
- `fee_usd`, `label_fee_usd`, `incomplete_deduction_pct`, `deduction_pct`, `late_credit_bonus_pct`, `bonus_pct`: 0
- `max_history_count`: 3
- `test_mode_only`: true
- `idempotency_required`: true
- `reply_signature.require_idempotency_key`: true
- `windows.overdue_check_schedule`: daily
- `windows.virtual_now_reference`: 2026-12-15T11:00:00Z
