"""Bounded capacity hints. No repository mutation or alternative target election."""
import re
import time


def slots(value):
    return value if type(value) is int and 0 < value <= 2 else 0


def _refresh(attempt, maximum, limit, active):
    """One bounded second look after a full worker scan. No fresh claim, no GitHub API."""
    if (not maximum or type(limit) is not int or not 1 <= limit <= len(active) < limit + maximum
            or len(active) > 64 or not getattr(attempt, "attempt_id", None)
            or getattr(attempt, "checked_capacity", False)
            or any(type(n) is not int or n <= 0 or not isinstance(head, str)
                   or not re.fullmatch("[a-f0-9]{40}", head) for n, head in active.items())):
        return None
    attempt.checked_capacity = True
    try:
        reply = attempt.client.call("beat", ticket=attempt.ticket, attempt=attempt.attempt_id,
                                    intake_check={"limit": limit, "slots": maximum,
                                                  "active": sorted(active)})
        if reply.get("ok") is True:
            return reply.get("capacity")
    except Exception:
        # A timeout/old coordinator keeps the original threshold.
        return None
    return None


def allowance(attempt, stage, policy, diagnostics):
    """Only an explicitly opted-in worker can reclaim up to two blocked reviews."""
    if not attempt or getattr(attempt, "stage", None) != stage or stage not in ("plan", "fix"):
        return 0
    if policy.get("active_fields") != ["review_backlog"] or not policy.get("allow_below_limit"):
        return 0
    config = getattr(getattr(attempt, "client", None), "config", {})
    maximum = slots(config.get("conflict_slots"))
    active = {r.get("number"): r.get("head") for r in diagnostics["review_backlog"] if isinstance(r, dict)}
    if len(active) != len(diagnostics["review_backlog"]):
        return 0
    hint = getattr(attempt, "capacity_hint", None)
    if hint is None or (isinstance(hint, dict) and type(hint.get("at")) is int
                        and time.time() - hint["at"] >= 900):
        hint = _refresh(attempt, maximum, policy.get("max_active"), active)
        attempt.capacity_hint = hint
    if not maximum or not isinstance(hint, dict) or type(hint.get("at")) is not int:
        return 0
    if not 0 <= time.time()-hint["at"] < 900 or hint.get("repo") != config.get("repository"):
        return 0
    pairs = hint.get("dirty")
    if not isinstance(pairs, list) or not 1 <= len(pairs) <= maximum:
        return 0
    seen = set()
    for pair in pairs:
        if not isinstance(pair, list) or len(pair) != 2:
            return 0
        n, head = pair
        if (type(n) is not int or n <= 0 or n in seen or not isinstance(head, str)
                or not re.fullmatch("[0-9a-f]{40}", head) or active.get(n) != head):
            return 0
        seen.add(n)
    return len(seen)


def pin_sync(attempt, target):
    """Optional notification after local signed election. Older coordinators stay exclusive."""
    if not attempt or getattr(attempt, "stage", None) != "merge" or not getattr(attempt, "attempt_id", None):
        return
    if attempt.client.config.get("parallel_sync") is not True or getattr(attempt, "direct_merge", None):
        return
    try:
        attempt.client.call("beat", ticket=attempt.ticket, attempt=attempt.attempt_id,
                            sync_target=[target["number"], target["head"]])
    except Exception:
        # A lost acknowledgement is not an invitation to re-elect or re-run the operation.
        print("Pool sync notification not confirmed", flush=True)
