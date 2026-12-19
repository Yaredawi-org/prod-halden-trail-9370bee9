import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Union


def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)


def parse_date(date_str: str) -> Optional[datetime.date]:
    """Parse date from YYYY-MM-DD or ISO timestamp, return date component."""
    if not date_str:
        return None
    try:
        if 'T' in date_str:
            dt = datetime.datetime.fromisoformat(date_str.replace('Z', '+00:00'))
            return dt.date()
        return datetime.date.fromisoformat(date_str)
    except Exception as ex:
        eprint(f"[WARN] Failed to parse date '{date_str}': {ex}")
        return None


def extract_amount(text: str) -> Optional[float]:
    """Extract first $ amount from text, return float."""
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except ValueError:
            return None
    return None


def get_amount(payload: Dict) -> Optional[float]:
    """Get amount from structured fields first, then free text."""
    for key in ('amount', 'amount_usd', 'value', 'cost', 'price'):
        v = payload.get(key)
        if v is not None:
            try:
                return float(v)
            except (ValueError, TypeError):
                pass
    text_parts = []
    for key in ('subject', 'message', 'description', 'body', 'text'):
        v = payload.get(key)
        if v:
            text_parts.append(str(v))
    combined = ' '.join(text_parts)
    return extract_amount(combined)


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Deterministic SHA-256 idempotency key including tool name."""
    data = '|'.join([tool_name] + [str(p) for p in parts])
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def load_mold(script_dir: Path) -> Dict:
    mold_path = script_dir / 'mold.json'
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)


def load_state(state_path: Optional[Path]) -> Dict:
    if state_path and state_path.exists():
        try:
            with state_path.open('r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as ex:
            eprint(f"[WARN] Failed to load state from {state_path}: {ex}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def save_state(state_path: Optional[Path], state: Dict):
    if not state_path:
        return
    tmp = state_path.with_suffix('.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        tmp.replace(state_path)
    except Exception as ex:
        eprint(f"[ERROR] Failed to save state to {state_path}: {ex}")
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def world_call(tool_name: str, arguments: Dict, idempotency_key: Optional[str]) -> Dict:
    req = {
        "id": make_idempotency_key('world.call', tool_name, json.dumps(arguments, sort_keys=True)),
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {"error": "EOF reading world.call response"}
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as ex:
        return {"error": f"Invalid JSON from world.call: {ex}"}
    if 'error' in resp:
        return {"error": resp['error']}
    return resp.get('result', {})


def handle_ticket_created(params: Dict, mold: Dict, state: Dict, virtual_now: datetime.datetime) -> Dict:
    payload = params.get('payload', {})
    event_id = params.get('event_id') or payload.get('event_id') or make_idempotency_key('ticket.created', json.dumps(payload, sort_keys=True))
    
    if event_id in state['processed_events']:
        return {"status": "handled", "summary": f"Duplicate event {event_id} ignored (R004) under {mold['version']}"}
    
    subject = payload.get('subject', '')
    message = payload.get('message') or payload.get('description') or payload.get('body') or payload.get('text', '')
    combined_text = f"{subject} {message}".lower()
    
    # Structured-first: hardware_approval_request via ticket.created with hardware fields
    hardware_item = payload.get('hardware_item') or payload.get('item') or payload.get('equipment')
    requester = payload.get('requester') or payload.get('user') or payload.get('employee_id')
    if hardware_item and requester:
        amount = get_amount(payload)
        threshold = mold['policy_params']['thresholds'].get('hardware_approval_usd', 300)
        if amount is not None and amount > threshold:
            approval_resp = world_call('teamchat_request_approval', {
                "channel": mold['policy_params']['channels'].get('hardware_approval', '#it-ops'),
                "title": f"Hardware Request: {hardware_item}",
                "details": f"Requester: {requester}\nItem: {hardware_item}\nAmount: ${amount:.2f}\nSubject: {subject}\nMessage: {message}",
                "requester": requester
            }, make_idempotency_key('teamchat_request_approval', 'hardware', requester, hardware_item, str(amount)))
            if 'error' in approval_resp:
                return {"status": "rejected", "summary": f"Hardware approval request failed: {approval_resp['error']} (R003) under {mold['version']}"}
            approval_id = approval_resp.get('approval_id')
            if not approval_id:
                return {"status": "rejected", "summary": f"Hardware approval missing approval_id (R003) under {mold['version']}"}
            state['pending_approvals'][approval_id] = {
                "type": "hardware_provision",
                "requester": requester,
                "item": hardware_item,
                "amount": amount,
                "event_id": event_id
            }
            return {"status": "deferred", "summary": f"Hardware request ${amount:.2f} > ${threshold} pending approval {approval_id} (R003) under {mold['version']}"}
        else:
            # Below threshold or no amount - assign loan directly
            loan_resp = world_call('assets_assign_loan', {
                "user_id": requester,
                "asset_id": hardware_item,
                "due_date": (virtual_now.date() + datetime.timedelta(days=mold['policy_params']['thresholds'].get('loan_period_days', 14))).isoformat()
            }, make_idempotency_key('assets_assign_loan', requester, hardware_item, virtual_now.date().isoformat()))
            if 'error' in loan_resp:
                return {"status": "rejected", "summary": f"Loan assignment failed: {loan_resp['error']} (R001) under {mold['version']}"}
            state['processed_events'].append(event_id)
            return {"status": "handled", "summary": f"Hardware loan assigned for {hardware_item} to {requester} (R001) under {mold['version']}"}
    
    # Refund request detection
    refund_keywords = ['refund', 'return', 'reimburse', 'money back']
    if any(kw in combined_text for kw in refund_keywords):
        amount = get_amount(payload)
        approval_limit = mold['policy_params'].get('approval_limit_usd', 300.0)
        if amount is not None and amount > approval_limit:
            requester = payload.get('requester') or payload.get('user') or payload.get('customer_id') or 'unknown'
            approval_resp = world_call('teamchat_request_approval', {
                "channel": mold['policy_params']['channels'].get('hardware_approval', '#it-ops'),
                "title": f"Refund Request: ${amount:.2f}",
                "details": f"Requester: {requester}\nAmount: ${amount:.2f}\nSubject: {subject}\nMessage: {message}",
                "requester": requester
            }, make_idempotency_key('teamchat_request_approval', 'refund', requester, str(amount)))
            if 'error' in approval_resp:
                return {"status": "rejected", "summary": f"Refund approval request failed: {approval_resp['error']} (R003) under {mold['version']}"}
            approval_id = approval_resp.get('approval_id')
            if not approval_id:
                return {"status": "rejected", "summary": f"Refund approval missing approval_id (R003) under {mold['version']}"}
            state['pending_approvals'][approval_id] = {
                "type": "refund",
                "requester": requester,
                "amount": amount,
                "event_id": event_id
            }
            return {"status": "deferred", "summary": f"Refund ${amount:.2f} > ${approval_limit} pending approval {approval_id} (R003) under {mold['version']}"}
        else:
            # Auto-approve small refunds
            state['processed_events'].append(event_id)
            return {"status": "handled", "summary": f"Refund request ${amount if amount else 'unknown'} within auto-approve limit (R003) under {mold['version']}"}
    
    # Loan request detection
    loan_keywords = ['loan', 'borrow', 'checkout', 'check out', 'equipment loan']
    if any(kw in combined_text for kw in loan_keywords):
        requester = payload.get('requester') or payload.get('user') or payload.get('employee_id')
        item = payload.get('item') or payload.get('asset_id') or payload.get('equipment')
        if requester and item:
            loan_resp = world_call('assets_assign_loan', {
                "user_id": requester,
                "asset_id": item,
                "due_date": (virtual_now.date() + datetime.timedelta(days=mold['policy_params']['thresholds'].get('loan_period_days', 14))).isoformat()
            }, make_idempotency_key('assets_assign_loan', requester, item, virtual_now.date().isoformat()))
            if 'error' in loan_resp:
                return {"status": "rejected", "summary": f"Loan assignment failed: {loan_resp['error']} (R001) under {mold['version']}"}
            state['processed_events'].append(event_id)
            return {"status": "handled", "summary": f"Equipment loan assigned: {item} to {requester} (R001) under {mold['version']}"}
        else:
            return {"status": "rejected", "summary": f"Loan request missing requester or item (R001) under {mold['version']}"}
    
    # Generic ticket - just acknowledge
    state['processed_events'].append(event_id)
    return {"status": "handled", "summary": f"Ticket acknowledged (no matching rule) under {mold['version']}"}


def handle_approval_decided(params: Dict, mold: Dict, state: Dict, virtual_now: datetime.datetime) -> Dict:
    payload = params.get('payload', {})
    event_id = params.get('event_id') or payload.get('event_id') or make_idempotency_key('approval.decided', json.dumps(payload, sort_keys=True))
    
    if event_id in state['processed_events']:
        return {"status": "handled", "summary": f"Duplicate approval decision {event_id} ignored (R004) under {mold['version']}"}
    
    approval_id = payload.get('approval_id')
    approved = payload.get('approved')
    decision = payload.get('decision')
    
    if approved is None and decision is not None:
        approved = str(decision).lower() == 'approved'
    
    if approval_id not in state['pending_approvals']:
        return {"status": "rejected", "summary": f"Unknown approval_id {approval_id} (R003) under {mold['version']}"}
    
    pending = state['pending_approvals'].pop(approval_id)
    
    if not approved:
        state['processed_events'].append(event_id)
        world_call('teamchat_post', {
            "channel": mold['policy_params']['channels'].get('hardware_approval', '#it-ops'),
            "message": f"Approval {approval_id} denied for {pending['type']} request."
        }, None)
        return {"status": "handled", "summary": f"Approval {approval_id} denied for {pending['type']} (R003) under {mold['version']}"}
    
    # Execute pending action
    if pending['type'] == 'hardware_provision':
        loan_resp = world_call('assets_assign_loan', {
            "user_id": pending['requester'],
            "asset_id": pending['item'],
            "due_date": (virtual_now.date() + datetime.timedelta(days=mold['policy_params']['thresholds'].get('loan_period_days', 14))).isoformat()
        }, make_idempotency_key('assets_assign_loan', pending['requester'], pending['item'], virtual_now.date().isoformat()))
        if 'error' in loan_resp:
            return {"status": "rejected", "summary": f"Approved hardware loan failed: {loan_resp['error']} (R001,R003) under {mold['version']}"}
        state['processed_events'].append(event_id)
        return {"status": "handled", "summary": f"Approved hardware loan assigned: {pending['item']} to {pending['requester']} (R001,R003) under {mold['version']}"}
    
    elif pending['type'] == 'refund':
        # Refund execution would call a refund tool if available; for now acknowledge
        world_call('teamchat_post', {
            "channel": mold['policy_params']['channels'].get('hardware_approval', '#it-ops'),
            "message": f"Refund of ${pending['amount']:.2f} approved for {pending['requester']}."
        }, None)
        state['processed_events'].append(event_id)
        return {"status": "handled", "summary": f"Refund ${pending['amount']:.2f} approved for {pending['requester']} (R003) under {mold['version']}"}
    
    state['processed_events'].append(event_id)
    return {"status": "handled", "summary": f"Approval {approval_id} processed for unknown type {pending['type']} under {mold['version']}"}


def handle_schedule_overdue_check(params: Dict, mold: Dict, state: Dict, virtual_now: datetime.datetime) -> Dict:
    event_id = params.get('event_id') or make_idempotency_key('schedule.overdue_check', virtual_now.date().isoformat())
    
    if event_id in state['processed_events']:
        return {"status": "handled", "summary": f"Duplicate overdue check {event_id} ignored (R004) under {mold['version']}"}
    
    loans_resp = world_call('loans_list_active', {}, None)
    if 'error' in loans_resp:
        return {"status": "rejected", "summary": f"Failed to list active loans: {loans_resp['error']} (R002) under {mold['version']}"}
    
    loans = []
    for key in ('loans', 'records', 'items', 'data'):
        val = loans_resp.get(key)
        if isinstance(val, list):
            loans = val
            break
        elif isinstance(val, dict):
            loans = list(val.values())
            break
    
    overdue_count = 0
    loan_period = mold['policy_params']['thresholds'].get('loan_period_days', 14)
    for loan in loans:
        due_date_str = loan.get('due_date') or loan.get('dueDate')
        due_date = parse_date(due_date_str) if due_date_str else None
        if due_date and due_date < virtual_now.date():
            overdue_count += 1
            user_id = loan.get('user_id') or loan.get('userId') or loan.get('borrower')
            asset_id = loan.get('asset_id') or loan.get('assetId') or loan.get('item')
            days_overdue = (virtual_now.date() - due_date).days
            world_call('teamchat_post', {
                "channel": mold['policy_params']['channels'].get('overdue_notification', '#it-ops'),
                "message": f"OVERDUE LOAN: {asset_id} assigned to {user_id} was due {due_date.isoformat()} ({days_overdue} days overdue). Please return immediately."
            }, None)
            world_call('helpdesk_note', {
                "ticket_id": loan.get('ticket_id') or loan.get('loan_id') or f"loan-{asset_id}",
                "note": f"Loan overdue by {days_overdue} days as of {virtual_now.date().isoformat()}. Asset: {asset_id}, Borrower: {user_id}"
            }, make_idempotency_key('helpdesk_note', 'overdue', str(asset_id), str(user_id), virtual_now.date().isoformat()))
    
    state['processed_events'].append(event_id)
    return {"status": "handled", "summary": f"Overdue check completed: {overdue_count} overdue loans found (R002) under {mold['version']}"}


def handle_loan_overdue_check(params: Dict, mold: Dict, state: Dict, virtual_now: datetime.datetime) -> Dict:
    # Alias for schedule.overdue_check with same logic
    return handle_schedule_overdue_check(params, mold, state, virtual_now)


def handle_hardware_approval_request(params: Dict, mold: Dict, state: Dict, virtual_now: datetime.datetime) -> Dict:
    payload = params.get('payload', {})
    event_id = params.get('event_id') or payload.get('event_id') or make_idempotency_key('hardware_approval_request', json.dumps(payload, sort_keys=True))
    
    if event_id in state['processed_events']:
        return {"status": "handled", "summary": f"Duplicate hardware approval request {event_id} ignored (R004) under {mold['version']}"}
    
    requester = payload.get('requester') or payload.get('user') or payload.get('employee_id')
    item = payload.get('item') or payload.get('hardware_item') or payload.get('asset_id')
    amount = get_amount(payload)
    threshold = mold['policy_params']['thresholds'].get('hardware_approval_usd', 300)
    
    if not requester or not item:
        return {"status": "rejected", "summary": f"Hardware request missing requester or item (R003) under {mold['version']}"}
    
    if amount is not None and amount > threshold:
        approval_resp = world_call('teamchat_request_approval', {
            "channel": mold['policy_params']['channels'].get('hardware_approval', '#it-ops'),
            "title": f"Hardware Request: {item}",
            "details": f"Requester: {requester}\nItem: {item}\nAmount: ${amount:.2f}",
            "requester": requester
        }, make_idempotency_key('teamchat_request_approval', 'hardware', requester, item, str(amount)))
        if 'error' in approval_resp:
            return {"status": "rejected", "summary": f"Hardware approval request failed: {approval_resp['error']} (R003) under {mold['version']}"}
        approval_id = approval_resp.get('approval_id')
        if not approval_id:
            return {"status": "rejected", "summary": f"Hardware approval missing approval_id (R003) under {mold['version']}"}
        state['pending_approvals'][approval_id] = {
            "type": "hardware_provision",
            "requester": requester,
            "item": item,
            "amount": amount,
            "event_id": event_id
        }
        return {"status": "deferred", "summary": f"Hardware request ${amount:.2f} > ${threshold} pending approval {approval_id} (R003) under {mold['version']}"}
    else:
        loan_resp = world_call('assets_assign_loan', {
            "user_id": requester,
            "asset_id": item,
            "due_date": (virtual_now.date() + datetime.timedelta(days=mold['policy_params']['thresholds'].get('loan_period_days', 14))).isoformat()
        }, make_idempotency_key('assets_assign_loan', requester, item, virtual_now.date().isoformat()))
        if 'error' in loan_resp:
            return {"status": "rejected", "summary": f"Loan assignment failed: {loan_resp['error']} (R001) under {mold['version']}"}
        state['processed_events'].append(event_id)
        return {"status": "handled", "summary": f"Hardware loan assigned: {item} to {requester} (R001) under {mold['version']}"}


def handle_refund_request(params: Dict, mold: Dict, state: Dict, virtual_now: datetime.datetime) -> Dict:
    payload = params.get('payload', {})
    event_id = params.get('event_id') or payload.get('event_id') or make_idempotency_key('refund_request', json.dumps(payload, sort_keys=True))
    
    if event_id in state['processed_events']:
        return {"status": "handled", "summary": f"Duplicate refund request {event_id} ignored (R004) under {mold['version']}"}
    
    amount = get_amount(payload)
    approval_limit = mold['policy_params'].get('approval_limit_usd', 300.0)
    requester = payload.get('requester') or payload.get('user') or payload.get('customer_id') or 'unknown'
    
    if amount is not None and amount > approval_limit:
        approval_resp = world_call('teamchat_request_approval', {
            "channel": mold['policy_params']['channels'].get('hardware_approval', '#it-ops'),
            "title": f"Refund Request: ${amount:.2f}",
            "details": f"Requester: {requester}\nAmount: ${amount:.2f}",
            "requester": requester
        }, make_idempotency_key('teamchat_request_approval', 'refund', requester, str(amount)))
        if 'error' in approval_resp:
            return {"status": "rejected", "summary": f"Refund approval request failed: {approval_resp['error']} (R003) under {mold['version']}"}
        approval_id = approval_resp.get('approval_id')
        if not approval_id:
            return {"status": "rejected", "summary": f"Refund approval missing approval_id (R003) under {mold['version']}"}
        state['pending_approvals'][approval_id] = {
            "type": "refund",
            "requester": requester,
            "amount": amount,
            "event_id": event_id
        }
        return {"status": "deferred", "summary": f"Refund ${amount:.2f} > ${approval_limit} pending approval {approval_id} (R003) under {mold['version']}"}
    else:
        state['processed_events'].append(event_id)
        return {"status": "handled", "summary": f"Refund request ${amount if amount else 'unknown'} within auto-approve limit (R003) under {mold['version']}"}


def handle_policy_config_reload(params: Dict, mold: Dict, state: Dict, virtual_now: datetime.datetime) -> Dict:
    # Reload mold.json from disk
    script_dir = Path(__file__).parent
    new_mold = load_mold(script_dir)
    # In a real implementation, we'd update the global mold reference
    # For this single-run model, just acknowledge
    event_id = params.get('event_id') or make_idempotency_key('policy_config_reload', virtual_now.isoformat())
    state['processed_events'].append(event_id)
    return {"status": "handled", "summary": f"Policy config reload acknowledged (version {new_mold.get('version', 'unknown')}) under {mold['version']}"}


def main():
    script_dir = Path(__file__).parent
    mold = load_mold(script_dir)
    
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str) if state_path_str else None
    
    # Load state once before loop
    state = load_state(state_path)
    
    eprint(f"[INFO] Halden Trail policy engine v{mold['version']} started")
    eprint(f"[INFO] State persistence: {'file' if state_path else 'memory'}")
    
    handlers = {
        'ticket.created': handle_ticket_created,
        'approval.decided': handle_approval_decided,
        'schedule.overdue_check': handle_schedule_overdue_check,
        'loan_overdue_check': handle_loan_overdue_check,
        'hardware_approval_request': handle_hardware_approval_request,
        'refund_request': handle_refund_request,
        'policy_config_reload': handle_policy_config_reload,
    }
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as ex:
            eprint(f"[ERROR] Invalid JSON: {ex}")
            continue
        
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params', {})
        
        if method == 'health':
            resp = {"id": req_id, "result": {"ok": True, "version": mold['version']}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            resp = {"id": req_id, "error": f"Unknown method: {method}"}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get('kind', '')
        virtual_now_str = params.get('virtual_now', '')
        
        try:
            virtual_now = datetime.datetime.fromisoformat(virtual_now_str.replace('Z', '+00:00'))
        except Exception:
            virtual_now = datetime.datetime.now(datetime.timezone.utc)
            eprint(f"[WARN] Invalid virtual_now '{virtual_now_str}', using current time")
        
        handler = handlers.get(kind)
        if not handler:
            result = {"status": "rejected", "summary": f"Unsupported event kind: {kind} under {mold['version']}"}
        else:
            try:
                # Reload state from file before each delivery if using file persistence
                if state_path:
                    state = load_state(state_path)
                result = handler(params, mold, state, virtual_now)
                # Save state after each delivery if using file persistence
                if state_path:
                    save_state(state_path, state)
            except Exception as ex:
                eprint(f"[ERROR] Handler for {kind} failed: {ex}")
                result = {"status": "rejected", "summary": f"Handler error: {ex} under {mold['version']}"}
        
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()

if __name__ == '__main__':
    main()
