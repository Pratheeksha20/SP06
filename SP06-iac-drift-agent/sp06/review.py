"""The request's life for people: status, history and notifications. All of it is read from recorded facts.

Statuses: pending, on_hold, approved, rejected. Plans and approvals stay the source of truth for safety;
nothing here can approve or apply.
"""
from __future__ import annotations

import json
import threading

REQUEST_KINDS = ("initial", "change")
FIX_KINDS = ("drift-restore", "accept-sync")
FOR_REQUESTER = {"held", "hold_removed", "approved", "rejected", "fix_approved", "fix_rejected"}
FOR_APPROVER = {"submitted", "resubmitted", "revised", "new_review", "fix_requested"}
SUBMISSIONS = {"submitted", "resubmitted", "revised"}
_lock = threading.Lock()


def origin(plan: dict) -> str:
    return plan.get("replan_of", plan["kind"])


def _allowed(plan: dict) -> bool:
    return plan["policy"]["decision"] == "allow"


def request_plan(ctx: dict) -> dict | None:
    """The newest plan that came from the request itself, not from a drift fix."""
    found = [p for p in ctx["plans"].values() if origin(p) in REQUEST_KINDS]
    return found[-1] if found else None


def status(ctx: dict) -> str:
    p, running = request_plan(ctx), bool(ctx.get("applied_spec"))
    if p is None:
        return "pending"
    if p.get("rejected"):
        return "approved" if running else "rejected"  # a rejected revision leaves the running version approved
    if p.get("hold"):
        return "on_hold"
    if not _allowed(p):
        return "on_hold" if p.get("answers_hold") else "approved" if running else "pending"
    return "approved" if p.get("applied") or p["plan_id"] in ctx["approvals"] else "pending"


def waiting_fix(ctx: dict) -> bool:
    """A drift fix that needs the approver's decision."""
    p = ctx["plans"].get(ctx.get("latest_plan_id"))
    return bool(p and origin(p) in FIX_KINDS and _allowed(p) and (p["changes"] or p["drift"])
                and not p.get("applied") and not p.get("rejected") and p["plan_id"] not in ctx["approvals"])


def ready_to_apply(ctx: dict) -> bool:
    p = ctx["plans"].get(ctx.get("latest_plan_id"))
    return bool(p and p["plan_id"] in ctx["approvals"] and not p.get("applied"))


def why_not_editable(ctx: dict) -> str | None:
    st, p = status(ctx), request_plan(ctx)
    if st == "rejected":
        return "This request was rejected and is closed. Start a new request."
    if st == "pending" and p and _allowed(p):
        return "This request is waiting for review. The approver can put it on hold if it needs a change."
    return None


def latest_request(ctx: dict) -> dict:
    """What the requester last submitted, even if a rule blocked it. Once approved, the version in use."""
    if status(ctx) == "approved":
        return ctx["spec"]["request"]
    for h in reversed(ctx.get("history", [])):
        if h.get("request"):
            return h["request"]
    return ctx["spec"]["request"]


def title(ctx: dict) -> str:
    r = latest_request(ctx)
    if r.get("title"):
        return r["title"]
    what = " and ".join(n for n, on in (("network", r["want_network"]), ("storage", r["want_storage"])) if on)
    return f"{r['environment'].capitalize()} {what} in {r['region']}"


def submitter(ctx: dict) -> str:
    p = request_plan(ctx)
    return p["requested_by"] if p else ctx["spec"]["request"]["owner"]


def summary(run_id: str, ctx: dict, fallback_time: float) -> dict:
    hist, r, p = ctx.get("history", []), latest_request(ctx), request_plan(ctx)
    return {"run_id": run_id, "title": title(ctx), "status": status(ctx), "requester": submitter(ctx),
            "environment": r["environment"], "region": r["region"], "cost_usd": p["cost"]["monthly_usd"] if p else 0,
            "revision": max(1, sum(h["action"] in SUBMISSIONS for h in hist)),
            "created_at": hist[0]["at"] if hist else fallback_time, "updated_at": hist[-1]["at"] if hist else fallback_time,
            "waiting_fix": waiting_fix(ctx), "ready_to_apply": ready_to_apply(ctx), "running": bool(ctx.get("applied_spec")),
            "blocked_by_rules": bool(p and not _allowed(p) and status(ctx) != "approved")}


def notifications(runs: list[tuple[str, dict]], user: str, role: str, seen: float) -> list[dict]:
    wanted = {"requester": FOR_REQUESTER, "approver": FOR_APPROVER}.get(role, set())
    out = [{"run_id": rid, "title": title(ctx), "action": h["action"], "by": h["by"], "note": h["note"], "at": h["at"],
            "unread": h["at"] > seen}
           for rid, ctx in runs for h in ctx.get("history", [])
           if h["action"] in wanted and h["by"] != user and (role != "requester" or submitter(ctx) == user)]
    return sorted(out, key=lambda n: n["at"], reverse=True)[:30]


def seen_at(root, user: str) -> float:
    p = root / "seen.json"
    return json.loads(p.read_text(encoding="utf-8")).get(user, 0) if p.exists() else 0


def mark_seen(root, user: str, at: float) -> None:
    with _lock:
        p = root / "seen.json"
        data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        data[user] = at
        root.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data), encoding="utf-8", newline="\n")
