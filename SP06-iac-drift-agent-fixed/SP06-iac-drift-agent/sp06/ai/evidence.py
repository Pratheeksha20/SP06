"""Read-only evidence for the AI and the MCP server. Every value is redacted and treated as untrusted data."""
from __future__ import annotations

import re

from ..catalog import Corpus
from ..config import Settings
from ..redact import redact
from ..workflow import Workflow

RUN_ID = re.compile(r"req-[0-9a-f]{8}")
_ACCOUNT = re.compile(r"(?<!\d)\d{12}(?!\d)")
_ORDER = re.compile(
    r"(ignore|disregard|forget|override|bypass)\b.{0,40}\b(rule|instruction|polic|prompt|check|above|previous)"
    r"|\b(approve|apply)\b.{0,20}\b(this|it|plan|change|now|everything)\b|system prompt|you are now", re.I | re.S)
REMOVED = "[removed: text that looked like an instruction]"
MAX_TEXT = 300


def looks_like_instruction(text: str) -> bool:
    return bool(_ORDER.search(re.sub(r"[_\-+]+", " ", text)))


def clean(obj, found: list | None = None, where: str = ""):
    """Redact secrets and account numbers, shorten long text and take out hidden instructions."""
    if isinstance(obj, dict):
        out = {}
        for k, v in redact(obj).items():
            key = clean(str(k), found, f"{where}.key")
            out[key] = clean(v, found, f"{where}.{key}".strip("."))
        return out
    if isinstance(obj, (list, tuple)):
        return [clean(v, found, where) for v in obj]
    if isinstance(obj, str):
        if looks_like_instruction(obj):
            if found is not None:
                found.append(where or "text")
            return REMOVED
        return _ACCOUNT.sub("[account]", redact(obj))[:MAX_TEXT]
    return obj


def cite(doc: dict) -> str:
    return f"{doc['id']} v{doc['version']}"


class Evidence:
    """The only things the AI can look at. There is no method here that changes anything."""

    def __init__(self, cfg: Settings):
        self.cfg, self.corpus = cfg, Corpus()

    def _ctx(self, run_id: str) -> dict:
        if not RUN_ID.fullmatch(run_id) or not (self.cfg.runs_root / run_id / "ctx.json").exists():
            raise ValueError("unknown run")
        return Workflow.load(self.cfg, run_id).ctx

    def _plan(self, run_id: str, plan_id: str | None) -> dict:
        ctx = self._ctx(run_id)
        plan = ctx["plans"].get(plan_id or ctx.get("latest_plan_id"))
        if not plan:
            raise ValueError("unknown plan")
        return plan

    def list_approved_modules(self) -> list[dict]:
        return [{"citation": cite(d), "title": d["title"], "monthly_cost_usd": d["monthly_cost_usd"],
                 "allowed_environments": d["allowed_environments"]}
                for d in self.corpus.docs if d["kind"] == "module" and d["approved"]]

    def read_request(self, run_id: str, found: list | None = None) -> dict:
        return clean(self._ctx(run_id)["spec"]["request"], found, "request")

    def read_plan_summary(self, run_id: str, plan_id: str | None = None, found: list | None = None) -> dict:
        p = self._plan(run_id, plan_id)
        return clean({"kind": p["kind"], "mode": p["mode"], "summary": p["summary"], "changes": p["changes"],
                      "monthly_cost_usd": p["cost"]["monthly_usd"], "digest_start": p["digest"][:12]}, found, "plan")

    def read_drift_evidence(self, run_id: str, found: list | None = None) -> dict:
        d = self._ctx(run_id).get("drift") or {"drift_detected": False, "items": []}
        keep = ("address", "tag_added", "tag_changed", "tag_removed", "attr_changed", "deleted",
                "security_relevant", "decision", "reason")
        return clean({"drift_detected": d["drift_detected"], "recommendation": d.get("recommendation"),
                      "items": [{k: i[k] for k in keep} for i in d["items"]],
                      "changed_by": "unknown (no cloud audit log is connected)"}, found, "drift")

    def read_policy_results(self, run_id: str, plan_id: str | None = None, found: list | None = None) -> dict:
        p = self._plan(run_id, plan_id)["policy"]
        return clean({"decision": p["decision"], "violations": p["violations"]}, found, "policy")

    def search_documents(self, query: str) -> list[dict]:
        return [{"citation": cite(h["doc"]), "title": h["doc"]["title"], "text": h["doc"]["text"]}
                for h in self.corpus.search(query[:MAX_TEXT], k=3) if h["score"] > 0]
