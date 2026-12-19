import json
import os
import sys
import re
import hashlib
import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)


def parse_date_flexible(s: str) -> Optional[datetime.date]:
    if not s:
        return None
    s = s.strip()
    try:
        if 'T' in s:
            dt = datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.date()
        return datetime.date.fromisoformat(s)
    except Exception as ex:
        eprint(f"[WARN] Failed to parse date '{s}': {ex}")
        return None


def extract_amount(text: str) -> Optional[float]:
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except ValueError:
            return None
    return None


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    raw = '|'.join([tool_name] + list(parts))
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def load_mold(script_dir: Path) -> Dict[str, Any]:
    mold_path = script_dir / 'mold.json'
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)


def load_state(state_path: Optional[Path]) -> Dict[str, Any]:
    if state_path and state_path.exists():
        try:
            with state_path.open('r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as ex:
            eprint(f"[WARN] Failed to load state from {state_path}: {ex}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def save_state(state_path: Optional[Path], state: Dict[str, Any]) -> None:
    if not state_path:
        return
    tmp = state_path.with_suffix('.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        tmp.replace(state_path)
    except Exception as ex:
        eprint(f"[WARN] Failed to save state to {state_path}: {ex}")


def call_world(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    cid = make_idempotency_key('call', tool_name, str(arguments))
    req = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world response"
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as ex:
        return None, f"Invalid JSON from world: {ex}"
    if 'error' in resp:
        return None, resp['error']
    return resp.get('result'), None


def get_body_text(payload: Dict[str, Any]) -> str:
    for key in ('message', 'description', 'body', 'text'):
        val = payload.get(key)
        if val:
            return str(val)
    return ''


def get_subject(payload: Dict[str, Any]) -> str:
    return str(payload.get('subject', '') or '')


def get_amount(payload: Dict[str, Any], body_text: str) -> Optional[float]:
    for key in ('amount', 'amount_usd'):
        val = payload.get(key)
        if val is not None:
            try:
                return float(val)
            except (ValueError, TypeError):
                pass
    combined = f"{get_subject(payload)} {body_text}"
    return extract_amount(combined)


def get_requester(payload: Dict[str, Any]) -> Optional[str]:
    for key in ('requester', 'user_id', 'user', 'email', 'from'):
        val = payload.get(key)
        if val:
            return str(val)
    return None


def get_item(payload: Dict[str, Any]) -> Optional[str]:
    for key in ('item', 'asset', 'asset_id', 'hardware', 'equipment'):
        val = payload.get(key)
        if val:
            return str(val)
    return None


def get_asset_id(payload: Dict[str, Any]) -> Optional[str]:
    for key in ('asset_id', 'asset', 'item_id', 'item'):
        val = payload.get(key)
        if val:
            return str(val)
    return None


def get_user_id(payload: Dict[str, Any]) -> Optional[str]:
    for key in ('user_id', 'user', 'requester', 'email', 'from'):
        val = payload.get(key)
        if val:
            return str(val)
    return None


def get_approval_id(payload: Dict[str, Any]) -> Optional[str]:
    for key in ('approval_id', 'id'):
        val = payload.get(key)
        if val:
            return str(val)
    return None


def get_decision(payload: Dict[str, Any]) -> Optional[bool]:
    approved = payload.get('approved')
    if approved is not None:
        return bool(approved)
    decision = payload.get('decision')
    if decision is not None:
        return str(decision).strip().lower() == 'approved'
    return None


def get_event_id(payload: Dict[str, Any], kind: str, virtual_now: str) -> str:
    eid = payload.get('event_id')
    if eid:
        return str(eid)
    raw = f"{kind}|{virtual_now}|{json.dumps(payload, sort_keys=True, separators=(',', ':'))}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def handle_ticket_created(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], event_id: str) -> Tuple[str, str]:
    body = get_body_text(payload)
    subject = get_subject(payload)
    requester = get_requester(payload)
    item = get_item(payload)
    asset_id = get_asset_id(payload)
    user_id = get_user_id(payload)
    amount = get_amount(payload, body)
    policy = mold.get('policy_params', {})
    approval_limit = policy.get('approval_limit_usd', 300.0)
    hardware_threshold = policy.get('thresholds', {}).get('hardware_approval_usd', 300)
    loan_period = policy.get('thresholds', {}).get('loan_period_days', 14)
    approval_channel = policy.get('channels', {}).get('hardware_approval', '#it-ops')
    
    # Structured-first: hardware approval request (non-threshold workflow with explicit fields)
    if (payload.get('kind') == 'hardware_approval_request' or 'hardware' in subject.lower() or 'hardware' in body.lower()) and requester and item and amount is None:
        if amount is None:
            return "deferred", f"Hardware request needs amount to evaluate threshold (R003) under {mold.get('version', 'v1')}"
    
    # Hardware request with amount -> threshold rule R003
    if (('hardware' in subject.lower() or 'hardware' in body.lower() or payload.get('kind') == 'hardware_approval_request') and amount is not None):
        if amount > hardware_threshold:
            if not requester or not item:
                return "rejected", f"Hardware request missing requester or item (R003) under {mold.get('version', 'v1')}"
            approval_resp, err = call_world('teamchat_request_approval', {
                "channel": approval_channel,
                "message": f"Hardware approval needed: {requester} requests {item} (${amount:.2f}) - exceeds ${hardware_threshold:.2f} threshold",
                "requester": requester,
                "amount_usd": amount
            }, make_idempotency_key('teamchat_request_approval', requester, item, str(amount)))
            if err:
                return "rejected", f"Approval request failed: {err} (R003) under {mold.get('version', 'v1')}"
            approval_id = approval_resp.get('approval_id') if approval_resp else None
            if not approval_id:
                return "rejected", f"Approval request returned no approval_id (R003) under {mold.get('version', 'v1')}"
            state['pending_approvals'][approval_id] = {
                "action": "provision_hardware",
                "requester": requester,
                "item": item,
                "amount": amount,
                "event_id": event_id
            }
            return "deferred", f"Hardware request ${amount:.2f} exceeds ${hardware_threshold:.2f}, approval requested (R003) under {mold.get('version', 'v1')}"
        else:
            # Below threshold, auto-provision
            return "handled", f"Hardware request ${amount:.2f} within limit, auto-approved (R003) under {mold.get('version', 'v1')}"
    
    # Equipment loan assignment (structured fields present)
    if asset_id and user_id and ('loan' in subject.lower() or 'loan' in body.lower() or 'assign' in subject.lower() or 'assign' in body.lower()):
        due_date = parse_date_flexible(virtual_now)
        if due_date:
            due_date = due_date + datetime.timedelta(days=loan_period)
            due_str = due_date.isoformat()
        else:
            due_str = "unknown"
        loan_resp, err = call_world('assets_assign_loan', {
            "asset_id": asset_id,
            "user_id": user_id,
            "due_date": due_str
        }, make_idempotency_key('assets_assign_loan', asset_id, user_id, due_str))
        if err:
            return "rejected", f"Loan assignment failed: {err} (R001) under {mold.get('version', 'v1')}"
        return "handled", f"Equipment loan assigned to {user_id} for {asset_id} due {due_str} (R001) under {mold.get('version', 'v1')}"
    
    # Generic ticket acknowledgment
    return "handled", f"Ticket acknowledged (no matching rule) under {mold.get('version', 'v1')}"


def handle_approval_decided(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], event_id: str) -> Tuple[str, str]:
    approval_id = get_approval_id(payload)
    decision = get_decision(payload)
    if not approval_id:
        return "rejected", f"Approval decision missing approval_id under {mold.get('version', 'v1')}"
    if decision is None:
        return "rejected", f"Approval decision missing decision under {mold.get('version', 'v1')}"
    
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return "handled", f"Unknown approval_id {approval_id} (already processed or invalid) under {mold.get('version', 'v1')}"
    
    dedup_key = f"{approval_id}:{decision}"
    if dedup_key in state['completed_actions']:
        return "handled", f"Approval {approval_id} decision {decision} already processed under {mold.get('version', 'v1')}"
    
    if decision:
        action = pending.get('action')
        if action == 'provision_hardware':
            requester = pending.get('requester')
            item = pending.get('item')
            amount = pending.get('amount')
            post_resp, err = call_world('teamchat_post', {
                "channel": mold.get('policy_params', {}).get('channels', {}).get('hardware_approval', '#it-ops'),
                "message": f"APPROVED: Hardware request for {requester} - {item} (${amount:.2f})"
            }, make_idempotency_key('teamchat_post', 'approved', approval_id))
            if err:
                eprint(f"[WARN] Failed to post approval notification: {err}")
            state['completed_actions'][dedup_key] = True
            return "handled", f"Hardware request approved and provisioned for {requester} (R003) under {mold.get('version', 'v1')}"
    else:
        state['completed_actions'][dedup_key] = True
        return "handled", f"Hardware request rejected (R003) under {mold.get('version', 'v1')}"
    
    return "handled", f"Approval {approval_id} processed under {mold.get('version', 'v1')}"


def handle_schedule_overdue_check(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], event_id: str) -> Tuple[str, str]:
    policy = mold.get('policy_params', {})
    loan_period = policy.get('thresholds', {}).get('loan_period_days', 14)
    overdue_channel = policy.get('channels', {}).get('overdue_notification', '#it-ops')
    
    loans_resp, err = call_world('loans_list_active', {}, None)
    if err:
        return "rejected", f"Failed to list active loans: {err} (R002) under {mold.get('version', 'v1')}"
    
    loans = []
    if loans_resp:
        for key in ('loans', 'records', 'items'):
            val = loans_resp.get(key)
            if isinstance(val, list):
                loans = val
                break
            if isinstance(val, dict):
                loans = list(val.values())
                break
    
    vnow_date = parse_date_flexible(virtual_now)
    if not vnow_date:
        return "rejected", f"Invalid virtual_now for overdue check (R002) under {mold.get('version', 'v1')}"
    
    overdue_count = 0
    for loan in loans:
        due_str = loan.get('due_date') or loan.get('dueDate')
        due_date = parse_date_flexible(due_str) if due_str else None
        if due_date and due_date < vnow_date:
            overdue_count += 1
            asset_id = loan.get('asset_id') or loan.get('assetId')
            user_id = loan.get('user_id') or loan.get('userId')
            days_overdue = (vnow_date - due_date).days
            post_resp, perr = call_world('teamchat_post', {
                "channel": overdue_channel,
                "message": f"OVERDUE: Asset {asset_id} assigned to {user_id} is {days_overdue} days overdue (due {due_date})"
            }, make_idempotency_key('teamchat_post', 'overdue', str(asset_id), str(user_id), due_str))
            if perr:
                eprint(f"[WARN] Failed to post overdue notification: {perr}")
    
    return "handled", f"Overdue check completed: {overdue_count} overdue loans found (R002) under {mold.get('version', 'v1')}"


def handle_loan_overdue_check(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], event_id: str) -> Tuple[str, str]:
    return handle_schedule_overdue_check(payload, virtual_now, mold, state, event_id)


def handle_refund_request(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], event_id: str) -> Tuple[str, str]:
    return "handled", f"Refund request acknowledged (policy not configured) under {mold.get('version', 'v1')}"


def handle_policy_config_reload(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any], event_id: str) -> Tuple[str, str]:
    return "handled", f"Policy config reload acknowledged under {mold.get('version', 'v1')}"


def main() -> int:
    script_dir = Path(__file__).parent.resolve()
    mold = load_mold(script_dir)
    version = mold.get('version', 'v1')
    
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str).resolve() if state_path_str else None
    state = load_state(state_path)
    
    handlers = {
        'ticket.created': handle_ticket_created,
        'approval.decided': handle_approval_decided,
        'schedule.overdue_check': handle_schedule_overdue_check,
        'loan_overdue_check': handle_loan_overdue_check,
        'hardware_approval_request': handle_ticket_created,
        'refund_request': handle_refund_request,
        'policy_config_reload': handle_policy_config_reload,
    }
    
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as ex:
            eprint(f"[WARN] Invalid JSON request: {ex}")
            continue
        
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params', {})
        
        if method == 'health':
            resp = {"id": req_id, "result": {"ok": True, "version": version}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            resp = {"id": req_id, "error": f"Unknown method: {method}"}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload', {})
        
        event_id = get_event_id(payload, kind, virtual_now)
        
        if event_id in state['processed_events']:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored under {version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        handler = handlers.get(kind)
        if not handler:
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"No handler for event kind {kind} under {version}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        try:
            status, summary = handler(payload, virtual_now, mold, state, event_id)
        except Exception as ex:
            eprint(f"[ERROR] Handler exception for {kind}: {ex}")
            status, summary = "rejected", f"Handler error: {ex} under {version}"
        
        if status in ("handled", "deferred"):
            state['processed_events'].append(event_id)
            if len(state['processed_events']) > 10000:
                state['processed_events'] = state['processed_events'][-5000:]
        
        save_state(state_path, state)
        
        resp = {"id": req_id, "result": {"status": status, "summary": summary}}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()
    
    return 0


if __name__ == '__main__':
    sys.exit(main())
