import json
import os
import sys
import re
import hashlib
import tempfile
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)


def parse_date(s: str) -> Optional[date]:
    if not s:
        return None
    s = s.strip()
    try:
        if 'T' in s:
            dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.date()
        return date.fromisoformat(s)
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
    data = tool_name + '|' + '|'.join(parts)
    return hashlib.sha256(data.encode()).hexdigest()[:32]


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
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}, "monotonic_counter": 0}


def save_state(state_path: Optional[Path], state: Dict[str, Any]) -> None:
    if not state_path:
        return
    try:
        with tempfile.NamedTemporaryFile('w', dir=state_path.parent, delete=False, encoding='utf-8') as tf:
            json.dump(state, tf, separators=(',', ':'))
            tmp_name = tf.name
        os.replace(tmp_name, state_path)
    except Exception as ex:
        eprint(f"[WARN] Failed to save state to {state_path}: {ex}")


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    req = {
        "id": make_idempotency_key("world.call", tool_name, idempotency_key or ""),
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
        return None, "EOF reading world.call response"
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as ex:
        return None, f"Invalid JSON from world.call: {ex}"
    if "error" in resp:
        return None, resp["error"]
    return resp.get("result"), None


def handle_ticket_created(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    payload = params.get("payload", {}) or {}
    kind = params.get("kind", "")
    virtual_now = params.get("virtual_now", "")
    event_id = payload.get("event_id") or payload.get("ticket_id") or f"evt-{state['monotonic_counter']}"
    state['monotonic_counter'] += 1
    
    if event_id in state["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate event {event_id} ignored (R004) under {mold['version']}"}
    
    subject = payload.get("subject", "") or ""
    message = payload.get("message", "") or payload.get("description", "") or payload.get("body", "") or payload.get("text", "") or ""
    combined_text = f"{subject} {message}".strip()
    
    requester = payload.get("requester_id") or payload.get("user_id") or payload.get("requester")
    item = payload.get("item_id") or payload.get("asset_id") or payload.get("item")
    amount = payload.get("amount") or payload.get("amount_usd")
    if amount is None:
        amount = extract_amount(combined_text)
    
    text_lower = combined_text.lower()
    is_loan = any(kw in text_lower for kw in ["loan", "borrow", "check out", "checkout", "equipment loan"])
    is_hardware = any(kw in text_lower for kw in ["hardware", "laptop", "monitor", "dock", "headset", "equipment request", "hardware request"])
    is_refund = any(kw in text_lower for kw in ["refund", "reimburse", "money back"])
    
    if is_loan and requester and item:
        assigned_date = parse_date(virtual_now)
        if not assigned_date:
            return {"status": "rejected", "summary": f"Invalid virtual_now date (R001) under {mold['version']}"}
        due_date = assigned_date + timedelta(days=mold["policy_params"].get("standard_window_days", 14))
        idem_key = make_idempotency_key("assets_assign_loan", requester, item, str(assigned_date))
        result, err = world_call("assets_assign_loan", {
            "requester_id": requester,
            "item_id": item,
            "assigned_date": assigned_date.isoformat(),
            "due_date": due_date.isoformat()
        }, idem_key)
        if err:
            return {"status": "rejected", "summary": f"Loan assignment failed: {err} (R001) under {mold['version']}"}
        state["processed_events"].append(event_id)
        save_state(state_path, state)
        return {"status": "handled", "summary": f"Equipment loan assigned to {requester} for {item} due {due_date} (R001) under {mold['version']}"}
    
    if is_hardware and requester and item:
        threshold = mold["policy_params"].get("thresholds", {}).get("hardware_approval_usd", 300)
        if amount is not None and amount > threshold:
            channel = mold["policy_params"].get("channels", {}).get("hardware_approval", "#it-ops")
            idem_key = make_idempotency_key("teamchat_request_approval", requester, item, str(amount), event_id)
            result, err = world_call("teamchat_request_approval", {
                "channel": channel,
                "requester_id": requester,
                "item_id": item,
                "amount_usd": amount,
                "reason": f"Hardware request for {item} (${amount:.2f}) exceeds ${threshold} threshold"
            }, idem_key)
            if err:
                return {"status": "rejected", "summary": f"Approval request failed: {err} (R003) under {mold['version']}"}
            approval_id = result.get("approval_id") if result else None
            if not approval_id:
                return {"status": "rejected", "summary": f"Approval request returned no approval_id (R003) under {mold['version']}"}
            state["pending_approvals"][approval_id] = {
                "action": "provision_hardware",
                "requester_id": requester,
                "item_id": item,
                "amount_usd": amount,
                "event_id": event_id
            }
            state["processed_events"].append(event_id)
            save_state(state_path, state)
            return {"status": "deferred", "summary": f"Hardware request ${amount:.2f} > ${threshold} pending approval {approval_id} (R003) under {mold['version']}"}
        else:
            idem_key = make_idempotency_key("assets_assign_loan", requester, item, str(parse_date(virtual_now) or date.today()))
            assigned_date = parse_date(virtual_now) or date.today()
            due_date = assigned_date + timedelta(days=mold["policy_params"].get("standard_window_days", 14))
            result, err = world_call("assets_assign_loan", {
                "requester_id": requester,
                "item_id": item,
                "assigned_date": assigned_date.isoformat(),
                "due_date": due_date.isoformat()
            }, idem_key)
            if err:
                return {"status": "rejected", "summary": f"Hardware assignment failed: {err} (R001) under {mold['version']}"}
            state["processed_events"].append(event_id)
            save_state(state_path, state)
            return {"status": "handled", "summary": f"Hardware request assigned (below threshold) to {requester} for {item} (R001) under {mold['version']}"}
    
    if is_refund:
        return {"status": "rejected", "summary": f"Refund requests not handled by current rules (R001) under {mold['version']}"}
    
    idem_key = make_idempotency_key("helpdesk_reply", event_id, "ack")
    result, err = world_call("helpdesk_reply", {
        "ticket_id": payload.get("ticket_id", event_id),
        "message": f"Received your request. A team member will review shortly.\n\n— Halden Trail Support ({mold['version']})"
    }, idem_key)
    if err:
        return {"status": "rejected", "summary": f"Ack reply failed: {err} under {mold['version']}"}
    state["processed_events"].append(event_id)
    save_state(state_path, state)
    return {"status": "handled", "summary": f"Ticket acknowledged (no matching rule) under {mold['version']}"}


def handle_approval_decided(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    payload = params.get("payload", {}) or {}
    approval_id = payload.get("approval_id")
    approved = payload.get("approved")
    if approved is None:
        decision = payload.get("decision", "")
        approved = str(decision).lower() == "approved"
    event_id = payload.get("event_id") or f"appr-{approval_id}-{approved}"
    
    if event_id in state["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate approval decision {event_id} ignored (R004) under {mold['version']}"}
    
    if not approval_id or approval_id not in state["pending_approvals"]:
        return {"status": "rejected", "summary": f"Unknown approval_id {approval_id} (R003) under {mold['version']}"}
    
    pending = state["pending_approvals"].pop(approval_id)
    
    if not approved:
        requester = pending.get("requester_id")
        item = pending.get("item_id")
        idem_key = make_idempotency_key("helpdesk_reply", approval_id, "rejected")
        result, err = world_call("helpdesk_reply", {
            "ticket_id": pending.get("event_id", approval_id),
            "message": f"Your hardware request for {item} was not approved.\n\n— Halden Trail Support ({mold['version']})"
        }, idem_key)
        state["processed_events"].append(event_id)
        save_state(state_path, state)
        return {"status": "handled", "summary": f"Hardware request for {item} rejected (R003) under {mold['version']}"}
    
    requester = pending.get("requester_id")
    item = pending.get("item_id")
    assigned_date = parse_date(params.get("virtual_now", "")) or date.today()
    due_date = assigned_date + timedelta(days=mold["policy_params"].get("standard_window_days", 14))
    idem_key = make_idempotency_key("assets_assign_loan", requester, item, str(assigned_date), approval_id)
    result, err = world_call("assets_assign_loan", {
        "requester_id": requester,
        "item_id": item,
        "assigned_date": assigned_date.isoformat(),
        "due_date": due_date.isoformat()
    }, idem_key)
    if err:
        state["pending_approvals"][approval_id] = pending
        return {"status": "rejected", "summary": f"Approved hardware assignment failed: {err} (R003) under {mold['version']}"}
    
    state["processed_events"].append(event_id)
    save_state(state_path, state)
    return {"status": "handled", "summary": f"Approved hardware request assigned to {requester} for {item} (R003) under {mold['version']}"}


def handle_schedule_overdue_check(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    virtual_now = params.get("virtual_now", "")
    now_date = parse_date(virtual_now) or date.today()
    
    result, err = world_call("loans_list_active", {}, None)
    if err:
        return {"status": "rejected", "summary": f"Failed to list active loans: {err} (R002) under {mold['version']}"}
    
    loans = []
    if result:
        if isinstance(result, dict):
            for key in ("loans", "records", "items", "data"):
                if key in result and isinstance(result[key], list):
                    loans = result[key]
                    break
            if not loans and "id" in result:
                loans = [result]
        elif isinstance(result, list):
            loans = result
    
    overdue_count = 0
    channel = mold["policy_params"].get("channels", {}).get("overdue_notification", "#it-ops")
    
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        due_str = loan.get("due_date") or loan.get("dueDate")
        due_date = parse_date(due_str) if due_str else None
        if due_date and due_date < now_date:
            overdue_count += 1
            requester = loan.get("requester_id") or loan.get("user_id") or "unknown"
            item = loan.get("item_id") or loan.get("asset_id") or "unknown"
            days_overdue = (now_date - due_date).days
            idem_key = make_idempotency_key("teamchat_post", channel, requester, item, str(due_date), str(now_date))
            msg = f"⚠ Overdue loan: {requester} has {item} (due {due_date}, {days_overdue} days overdue)"
            result2, err2 = world_call("teamchat_post", {"channel": channel, "message": msg}, idem_key)
            if err2:
                eprint(f"[WARN] Failed to post overdue notification: {err2}")
    
    event_id = params.get("payload", {}).get("event_id") or f"sched-overdue-{state['monotonic_counter']}"
    state['monotonic_counter'] += 1
    if event_id not in state["processed_events"]:
        state["processed_events"].append(event_id)
    save_state(state_path, state)
    return {"status": "handled", "summary": f"Overdue check completed: {overdue_count} overdue loans found (R002) under {mold['version']}"}


def handle_loan_overdue_check(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    return handle_schedule_overdue_check(params, mold, state, state_path)


def handle_hardware_approval_request(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    payload = params.get("payload", {}) or {}
    requester = payload.get("requester_id") or payload.get("user_id")
    item = payload.get("item_id") or payload.get("asset_id")
    amount = payload.get("amount_usd") or payload.get("amount")
    event_id = payload.get("event_id") or f"hw-appr-{state['monotonic_counter']}"
    state['monotonic_counter'] += 1
    
    if event_id in state["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate hardware approval request {event_id} ignored (R004) under {mold['version']}"}
    
    if not requester or not item:
        return {"status": "rejected", "summary": f"Hardware request missing requester or item (R003) under {mold['version']}"}
    
    threshold = mold["policy_params"].get("thresholds", {}).get("hardware_approval_usd", 300)
    if amount is not None and amount > threshold:
        channel = mold["policy_params"].get("channels", {}).get("hardware_approval", "#it-ops")
        idem_key = make_idempotency_key("teamchat_request_approval", requester, item, str(amount), event_id)
        result, err = world_call("teamchat_request_approval", {
            "channel": channel,
            "requester_id": requester,
            "item_id": item,
            "amount_usd": amount,
            "reason": f"Hardware request for {item} (${amount:.2f}) exceeds ${threshold} threshold"
        }, idem_key)
        if err:
            return {"status": "rejected", "summary": f"Approval request failed: {err} (R003) under {mold['version']}"}
        approval_id = result.get("approval_id") if result else None
        if not approval_id:
            return {"status": "rejected", "summary": f"Approval request returned no approval_id (R003) under {mold['version']}"}
        state["pending_approvals"][approval_id] = {
            "action": "provision_hardware",
            "requester_id": requester,
            "item_id": item,
            "amount_usd": amount,
            "event_id": event_id
        }
        state["processed_events"].append(event_id)
        save_state(state_path, state)
        return {"status": "deferred", "summary": f"Hardware request ${amount:.2f} > ${threshold} pending approval {approval_id} (R003) under {mold['version']}"}
    
    assigned_date = parse_date(params.get("virtual_now", "")) or date.today()
    due_date = assigned_date + timedelta(days=mold["policy_params"].get("standard_window_days", 14))
    idem_key = make_idempotency_key("assets_assign_loan", requester, item, str(assigned_date))
    result, err = world_call("assets_assign_loan", {
        "requester_id": requester,
        "item_id": item,
        "assigned_date": assigned_date.isoformat(),
        "due_date": due_date.isoformat()
    }, idem_key)
    if err:
        return {"status": "rejected", "summary": f"Hardware assignment failed: {err} (R001) under {mold['version']}"}
    state["processed_events"].append(event_id)
    save_state(state_path, state)
    return {"status": "handled", "summary": f"Hardware request assigned (below threshold) to {requester} for {item} (R001) under {mold['version']}"}


def handle_refund_request(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    return {"status": "rejected", "summary": f"Refund requests not handled by current rules under {mold['version']}"}


def handle_policy_config_reload(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], state_path: Optional[Path]) -> Dict[str, Any]:
    return {"status": "handled", "summary": f"Policy config reload acknowledged (no-op) under {mold['version']}"}


def main() -> None:
    script_dir = Path(__file__).parent
    mold = load_mold(script_dir)
    
    state_path_str = os.environ.get("RUNTIME_STATE_PATH")
    state_path = Path(state_path_str) if state_path_str else None
    
    state = load_state(state_path)
    
    handlers = {
        "ticket.created": handle_ticket_created,
        "approval.decided": handle_approval_decided,
        "schedule.overdue_check": handle_schedule_overdue_check,
        "loan_overdue_check": handle_loan_overdue_check,
        "hardware_approval_request": handle_hardware_approval_request,
        "refund_request": handle_refund_request,
        "policy_config_reload": handle_policy_config_reload,
    }
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as ex:
            eprint(f"[WARN] Invalid JSON input: {ex}")
            continue
        
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params", {}) or {}
        
        if method == "health":
            resp = {"id": req_id, "result": {"ok": True, "version": mold["version"]}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        if method != "deliver":
            resp = {"id": req_id, "error": f"Unknown method: {method}"}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get("kind", "")
        handler = handlers.get(kind)
        
        if not handler:
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unsupported event kind: {kind} under {mold['version']}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        try:
            result = handler(params, mold, state, state_path)
        except Exception as ex:
            eprint(f"[ERROR] Handler for {kind} raised: {ex}")
            result = {"status": "rejected", "summary": f"Handler error: {ex} under {mold['version']}"}
        
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()


if __name__ == "__main__":
    main()
