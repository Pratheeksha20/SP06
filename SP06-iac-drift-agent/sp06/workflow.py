"""Orchestrator: wires the six agents into the request -> plan -> approve -> apply -> drift loop."""
from __future__ import annotations

import hmac
import json
import os
from pathlib import Path

from . import approval as appr
from . import review
from .agents import architecture, drift, iac, policy, requirements
from .agents.drift import actionable
from .agents.execution import ExecutionAgent
from .audit import AuditLog
from .catalog import Corpus
from .config import Settings
from .engine import make_runner
from .models import ResourceSpec
from .redact import redact
from .trace import Trace

REPLAN_CODES = {"digest_mismatch", "stale_plan", "expired", "bad_signature", "apply_failed"}


class RequestClosed(RuntimeError):
    """The approver rejected this request, so it cannot be changed any more."""


class Workflow:
    def __init__(self, cfg: Settings, run_id: str):
        self.cfg, self.run_id = cfg, run_id
        self.dir = cfg.runs_root / run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.dir.chmod(0o700)
        self.actor: str | None = None  # signed-in user, set by the API
        self.runner = make_runner(cfg, self.dir)
        self.audit = AuditLog(self.dir / "audit.jsonl", cfg.clock)
        self.trace = Trace(self.dir / "trace.json", cfg.clock)
        self.corpus = Corpus()
        self.executor = ExecutionAgent(self.runner, cfg, self.audit)
        self.ctx = json.loads((self.dir / "ctx.json").read_text(encoding="utf-8")) if (self.dir / "ctx.json").exists() else {
            "plans": {}, "approvals": {}, "seq": 0}

    # ---- construction ---------------------------------------------------
    @classmethod
    def create(cls, cfg: Settings, raw: dict | str, actor: str | None = None,
               request_id: str | None = None) -> "Workflow":
        spec = requirements.run(raw, request_id)
        wf = cls(cfg, spec.request_id)
        wf.actor = actor
        wf.ctx["spec"] = spec.model_dump()
        wf.ctx["committed_spec"] = spec.model_dump()
        wf._save()
        wf.audit.record("request_received", request=spec.request.model_dump())
        wf.trace.step("requirements", "validate_request", input=raw if isinstance(raw, dict) else {"text": raw},
                      output={"request_id": spec.request_id, "needs": spec.needs, "required_tags": spec.required_tags})
        return wf

    @classmethod
    def load(cls, cfg: Settings, run_id: str) -> "Workflow":
        if not (cfg.runs_root / run_id / "ctx.json").exists():
            raise KeyError(run_id)
        return cls(cfg, run_id)

    @property
    def spec(self) -> ResourceSpec:
        return ResourceSpec(**self.ctx["spec"])

    def _save(self) -> None:
        (self.dir / "ctx.json").write_text(json.dumps(self.ctx, indent=2, default=str), encoding="utf-8", newline="\n")

    def _note(self, action: str, by: str | None = None, note: str = "", plan_id: str | None = None, request: dict | None = None):
        """One line in the request's history. It is kept for good and also feeds the notifications."""
        self.ctx.setdefault("history", []).append({
            "at": self.cfg.clock(), "by": by or self.actor or self.spec.request.owner, "action": action, "note": note,
            "plan_id": plan_id or self.ctx.get("latest_plan_id")} | ({"request": request} if request else {}))
        self._save()

    # ---- design + generate ---------------------------------------------
    def design(self, spec: ResourceSpec | None = None) -> dict:
        spec = spec or self.spec
        selection = architecture.run(spec, self.corpus)
        self.trace.step("architecture", "select_modules", input={"needs": spec.needs, "environment": spec.request.environment,
                        "budget": spec.request.budget_usd_month},
                        evidence=[{"module": s["module_id"], "rag_score": s["score"]} for s in selection["selected"]],
                        output={"selected": [s["module_id"] for s in selection["selected"]],
                                "rejected": selection["rejected"], "est_cost": selection["est_monthly_cost_usd"]})
        self.ctx["selection"] = selection
        self._save()
        return selection

    def generate(self, spec: ResourceSpec | None = None) -> None:
        spec, selection = spec or self.spec, self.ctx["selection"]
        gen = iac.generate(spec, selection, self.dir, self.cfg.account_id)
        val = iac.validate(self.runner)
        self.trace.step("iac", "generate_and_validate", tool_call={"tool": "terraform init/fmt/validate", "workdir": str(self.dir.name)},
                        output={"files": gen["files"], "validation_ok": val["ok"]})
        if not val["ok"]:
            raise RuntimeError(f"generated configuration failed validation: {val}")
        self.ctx.update(spec=spec.model_dump(), protected_digest=gen["protected_digest"])
        self._save()

    def _design_and_generate(self, spec: ResourceSpec) -> None:
        self.design(spec)
        self.generate(spec)

    # ---- plan -----------------------------------------------------------
    def _plan(self, kind: str, refresh_only: bool = False, requested_by: str | None = None) -> dict:
        self.ctx["seq"] += 1
        plan_id = f"{self.run_id}-{self.ctx['seq']:02d}-{kind}"
        path = self.dir / "plans" / f"{plan_id}.tfplan.json"
        plan = self.runner.plan(path, refresh_only=refresh_only)
        decision = policy.evaluate(plan, self.spec, self.ctx["selection"], self.cfg,
                                   integrity_ok=iac.protected_digest(self.dir) == self.ctx["protected_digest"],
                                   workdir=self.dir)
        summary: dict = {}
        for c in actionable(plan):
            k = "+".join(c["change"]["actions"])
            summary[k] = summary.get(k, 0) + 1
        sel = self.ctx["selection"]
        cost = {"monthly_usd": sel["est_monthly_cost_usd"], "basis": sel["cost_basis"],
                "lines": [{"module": m["module_id"], "usd": m["monthly_cost_usd"], "assumption": m["assumptions"]}
                          for m in sel["selected"]]}
        bundle = {"plan_id": plan_id, "kind": kind, "mode": plan["mode"],
                  "requested_by": requested_by or self.actor or self.spec.request.owner, "path": str(path),
                  "digest": appr.plan_digest(path), "summary": summary, "policy": decision, "cost": cost,
                  "changes": [{"address": c["address"], "actions": c["change"]["actions"]} for c in actionable(plan)],
                  "drift": [c["address"] for c in plan.get("resource_drift", [])] if refresh_only else []}
        self.ctx["plans"][plan_id] = bundle
        self.ctx["latest_plan_id"] = plan_id
        self._save()
        self.audit.record("plan_created", plan_id=plan_id, kind=kind, digest=bundle["digest"], summary=summary)
        self.audit.record("policy_decision", plan_id=plan_id, decision=decision["decision"],
                          violations=decision["violations"])
        self.trace.step("policy", "evaluate_plan", input={"plan_id": plan_id, "summary": summary},
                        tool_call={"tool": "plan", "refresh_only": refresh_only},
                        decision={"decision": decision["decision"], "violations": decision["violations"]},
                        output={"digest": bundle["digest"]})
        return bundle

    def prepare(self) -> dict:
        """FR-02/FR-03: generate, validate, plan, policy-check, export evidence."""
        self.design()
        self.generate()
        return self.initial_plan()

    def initial_plan(self) -> dict:
        bundle = self._plan("initial")
        self._note("submitted", request=self.ctx["spec"]["request"])
        (self.dir / "evidence").mkdir(exist_ok=True)
        (self.dir / "evidence" / f"{bundle['plan_id']}.policy.json").write_text(json.dumps(bundle["policy"], indent=2), encoding="utf-8", newline="\n")
        (self.dir / "evidence" / f"{bundle['plan_id']}.plan.json").write_text(
            json.dumps(self.runner.show_json(Path(bundle["path"])), indent=2), encoding="utf-8", newline="\n")
        return bundle

    def change_request(self, raw: dict | str) -> dict:
        """A modified request against an existing run. Denied plans revert the working config."""
        new_spec = requirements.run(raw, request_id=self.run_id)
        prev = self.ctx["plans"].get(self.ctx.get("latest_plan_id"), {})
        if prev.get("rejected") and not self.ctx.get("applied_spec"):
            raise RequestClosed("This request was rejected and is closed. Start a new request.")
        # A denied correction still belongs to the same hold, so that the requester can try again.
        hold = prev.get("hold") or (prev.get("answers_hold") if prev.get("policy", {}).get("decision") == "deny" else None)
        corrects = hold or prev.get("policy", {}).get("decision") == "deny"
        # A new revision replaces an approval that nobody has used yet.
        for pid in [p for p in self.ctx["approvals"] if not self.ctx["plans"][p].get("applied")]:
            del self.ctx["approvals"][pid]
        self.audit.record("request_changed", request=new_spec.request.model_dump())
        self._design_and_generate(new_spec)
        bundle = self._plan("change")
        if hold:
            old, new = hold["request"], new_spec.request.model_dump()
            bundle["answers_hold"] = hold
            bundle["changed_fields"] = [{"field": k, "old": old.get(k), "new": v} for k, v in new.items() if old.get(k) != v]
        denied = bundle["policy"]["decision"] == "deny"
        self._note("blocked_by_rules" if denied else "resubmitted" if corrects else "revised", request=new_spec.request.model_dump(),
                   note="; ".join(v["message"] for v in bundle["policy"]["violations"])[:300])
        if denied:
            old = ResourceSpec(**self.ctx["committed_spec"])
            self._design_and_generate(old)
            self._save()
            bundle["reverted_working_config"] = True
        else:
            self.ctx["committed_spec"] = new_spec.model_dump()
            self._save()
        return bundle

    # ---- approve / apply ------------------------------------------------
    def approve(self, plan_id: str | None = None, approver: str = "arb-reviewer", remarks: str = "") -> dict:
        plan_id = plan_id or self.ctx["latest_plan_id"]
        b = self.ctx["plans"][plan_id]
        if b.get("rejected"):
            self.audit.record("approval_rejected", plan_id=plan_id, approver=approver, code="plan_rejected")
            return {"status": "refused", "code": "plan_rejected", "message": "this plan was rejected"}
        if b.get("hold"):
            self.audit.record("approval_rejected", plan_id=plan_id, approver=approver, code="on_hold")
            return {"status": "refused", "code": "on_hold", "message": "this plan is on hold; wait for the changes or remove the hold"}
        try:
            a = appr.issue(Path(b["path"]), plan_id, approver, b["requested_by"], b["policy"], self.cfg,
                           reviewed_digest=b["digest"])
        except appr.ApprovalError as e:
            self.audit.record("approval_rejected", plan_id=plan_id, approver=approver, code=e.code)
            self.trace.step("approval", "issue_approval", decision={"decision": "refused", "code": e.code})
            out = {"status": "refused", "code": e.code, "message": str(e)}
            if e.code in REPLAN_CODES:
                out["new_plan"] = self._replan(b, e.code)
            return out
        self.ctx["approvals"][plan_id] = a
        remarks = " ".join(redact(remarks).split())[:300]
        self._note("fix_approved" if review.origin(b) in review.FIX_KINDS else "approved", approver, remarks, plan_id)
        self.audit.record("approval_issued", plan_id=plan_id, approver=approver, digest=a["plan_digest"], remarks=remarks,
                          account=a["account"], workspace=a["workspace"], expires_at=a["expires_at"])
        self.trace.step("approval", "issue_approval", output={"plan_id": plan_id, "digest": a["plan_digest"],
                                                              "expires_at": a["expires_at"]})
        return {"status": "approved", "approval": a}

    def _cannot_review(self, plan_id: str, approver: str, reason: str) -> dict | None:
        b = self.ctx["plans"][plan_id]
        if not 5 <= len(reason) <= 300:
            return {"status": "refused", "code": "reason_needed", "message": "write a reason of 5 to 300 characters"}
        if b.get("applied"):
            return {"status": "refused", "code": "already_applied", "message": "this plan was already applied"}
        if b.get("rejected"):
            return {"status": "refused", "code": "plan_rejected", "message": "this plan was already rejected"}
        if plan_id != self.ctx["latest_plan_id"]:
            return {"status": "refused", "code": "not_latest", "message": "a newer plan exists; reload the page and review that one"}
        if approver == b["requested_by"]:
            return {"status": "refused", "code": "separation_of_duties", "message": "the requester cannot review this plan"}
        return None

    def hold(self, plan_id: str | None, approver: str, reason: str) -> dict:
        """Pause the newest plan and ask for changes. The request stays open. A corrected request makes a new plan."""
        plan_id = plan_id or self.ctx["latest_plan_id"]
        b, reason = self.ctx["plans"][plan_id], " ".join(redact(reason).split())
        if no := self._cannot_review(plan_id, approver, reason):
            return no
        if b.get("hold"):
            return {"status": "refused", "code": "on_hold", "message": "this plan is already on hold"}
        if review.origin(b) in review.FIX_KINDS:
            return {"status": "refused", "code": "not_a_request", "message": "a drift fix cannot be put on hold; accept or reject it"}
        b["hold"] = {"by": approver, "reason": reason, "at": self.cfg.clock(), "request": self.ctx["spec"]["request"]}
        revoked = self.ctx["approvals"].pop(plan_id, None) is not None
        self._note("held", approver, reason, plan_id)
        self.audit.record("plan_on_hold", plan_id=plan_id, approver=approver, reason=reason, approval_revoked=revoked)
        self.trace.step("approval", "hold", decision={"decision": "hold", "plan_id": plan_id})
        return {"status": "on_hold", "plan_id": plan_id, "reason": reason, "approval_revoked": revoked}

    def remove_hold(self, plan_id: str | None, approver: str) -> dict:
        """No change is needed after all. The plan waits for approval again; this does not approve it."""
        plan_id = plan_id or self.ctx["latest_plan_id"]
        b = self.ctx["plans"][plan_id]
        if not b.get("hold") or b.get("rejected") or plan_id != self.ctx["latest_plan_id"]:
            return {"status": "refused", "code": "not_on_hold", "message": "the newest plan is not on hold"}
        b["hold"] = None
        self._note("hold_removed", approver, plan_id=plan_id)
        self.audit.record("hold_removed", plan_id=plan_id, approver=approver)
        return {"status": "awaiting_approval", "plan_id": plan_id}

    def reject(self, plan_id: str | None, approver: str, reason: str) -> dict:
        """The final no. This plan can never be approved or applied."""
        plan_id = plan_id or self.ctx["latest_plan_id"]
        b, reason = self.ctx["plans"][plan_id], " ".join(redact(reason).split())
        if no := self._cannot_review(plan_id, approver, reason):
            return no
        b["rejected"] = {"by": approver, "reason": reason, "at": self.cfg.clock()}
        revoked = self.ctx["approvals"].pop(plan_id, None) is not None
        origin = b.get("replan_of", b["kind"])
        if origin == "accept-sync":
            iac.set_extra_tags(self.dir, self.ctx.get("tags_before_accept", {}))  # undo the proposed code change
        elif origin == "change" and self.ctx.get("applied_spec"):
            old = ResourceSpec(**self.ctx["applied_spec"])
            self._design_and_generate(old)
            self.ctx["committed_spec"] = old.model_dump()
        self._note("fix_rejected" if origin in review.FIX_KINDS else "rejected", approver, reason, plan_id)
        self.audit.record("plan_rejected", plan_id=plan_id, approver=approver, reason=reason, approval_revoked=revoked)
        self.trace.step("approval", "send_back", decision={"decision": "rejected", "plan_id": plan_id})
        return {"status": "rejected", "plan_id": plan_id, "reason": reason, "approval_revoked": revoked}

    def _replan(self, old: dict, reason: str) -> dict:
        new = self._plan("replan", requested_by=old["requested_by"])
        new["replan_of"] = old.get("replan_of", old["kind"])
        self._note("new_review", "system", {"expired": "The approval expired before it was used.",
                   "digest_mismatch": "The plan file was changed after it was made.",
                   "stale_plan": "The resources changed after this plan was made.",
                   "apply_failed": "Applying the plan failed."}.get(reason, reason.replace("_", " ")))
        self.audit.record("review_required", reason=reason, new_plan_id=new["plan_id"])
        return {"plan_id": new["plan_id"], "summary": new["summary"], "decision": new["policy"]["decision"]}

    def apply(self, plan_id: str | None = None) -> dict:
        plan_id = plan_id or self.ctx["latest_plan_id"]
        a = self.ctx["approvals"].get(plan_id)
        b = self.ctx["plans"][plan_id]
        if b.get("applied"):
            self.audit.record("apply_blocked", plan_id=plan_id, code="already_applied")
            return {"status": "blocked", "code": "already_applied", "message": "this plan was already applied once"}
        if b.get("rejected"):
            self.audit.record("apply_blocked", plan_id=plan_id, code="plan_rejected")
            return {"status": "blocked", "code": "plan_rejected", "message": "this plan was rejected by the approver"}
        if b.get("hold"):
            self.audit.record("apply_blocked", plan_id=plan_id, code="on_hold")
            return {"status": "blocked", "code": "on_hold", "message": "this plan is on hold"}
        if a is None:
            self.audit.record("apply_blocked", plan_id=plan_id, code="no_approval")
            return {"status": "blocked", "code": "no_approval", "message": "plan has no approval"}
        self.trace.step("execution", "apply_saved_plan", tool_call={"plan_id": plan_id, "digest": a["plan_digest"],
                                                                     "allow_destroy": False})
        res = self.executor.apply(Path(b["path"]), a, self.dir / "plans")
        if res["status"] == "blocked" and res["code"] in REPLAN_CODES:
            res["new_plan"] = self._replan(b, res["code"])
        if res["status"] == "applied":
            b["applied"] = True
            self.ctx["applied_spec"] = self.ctx["spec"]
            self._note("applied", plan_id=plan_id)
        if res["status"] == "applied" and b["kind"] in ("initial", "change", "replan", "drift-restore"):
            self.ctx["committed_spec"] = self.ctx["spec"]
            self._save()
        origin = b.get("replan_of", b["kind"])
        if res["status"] == "applied" and origin in ("accept-sync", "drift-restore"):
            how = "accepted in code" if origin == "accept-sync" else "restored to declared state"
            for h in self.ctx.get("drift_history", []):
                if h["resolution"] == "pending" and (origin == "drift-restore") == (h["recommendation"] == "restore"):
                    h["resolution"] = how
            self._save()
        self.trace.step("execution", "apply_result", output=res)
        return res

    # ---- drift ----------------------------------------------------------
    def detect_drift(self, intent: str | dict = "unknown") -> dict:
        refresh = self._plan("drift-refresh", refresh_only=True)
        restore = self._plan("drift-restore")
        rp = self.runner.show_json(Path(refresh["path"]))
        np_ = self.runner.show_json(Path(restore["path"]))
        report = drift.interpret(rp, np_, intent, self.corpus)
        self.ctx["drift"] = report
        hist = self.ctx.setdefault("drift_history", [])
        for it in report["items"]:
            if it["decision"] == "accept":
                cls = "intentional"
            elif it["security_relevant"] or intent == "unauthorized" or (isinstance(intent, dict) and intent.get(it["address"]) == "unauthorized"):
                cls = "unauthorized"
            else:
                cls = "unclassified"
            hist.append({"ts": self.cfg.clock(), "address": it["address"], "classification": cls,
                         "recommendation": it["decision"], "reason": it["reason"], "resolution": "pending",
                         "changes": {"tag_added": it["tag_added"], "tag_removed": it["tag_removed"],
                                     "tag_changed": it["tag_changed"], "attr_changed": it["attr_changed"],
                                     "deleted": it["deleted"]}})
        self.ctx["drift_refresh_plan"] = refresh["plan_id"]
        self.ctx["latest_plan_id"] = restore["plan_id"]
        self._save()
        if review.waiting_fix(self.ctx) and report["recommendation"] != "accept_update_code":
            self._note("fix_requested", note="Drift was found. A plan to restore the approved setup is ready.")
        (self.dir / "evidence").mkdir(exist_ok=True)
        (self.dir / "evidence" / "drift-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8", newline="\n")
        self.audit.record("drift_detected", detected=report["drift_detected"], recommendation=report["recommendation"],
                          addresses=[i["address"] for i in report["items"]], intent=intent)
        self.trace.step("drift", "interpret_plans", input={"intent": intent, "refresh_plan": refresh["plan_id"],
                        "normal_plan": restore["plan_id"]}, evidence=report.get("retrieved") or report["citations"],
                        output={"recommendation": report["recommendation"], "rationale": report["rationale"]})
        return {"report": report, "refresh_plan": refresh, "restore_plan": restore}

    def accept_drift(self) -> dict:
        """FR-05 path A: update the code and prepare a refresh-only sync plan. A person must still approve it."""
        rep = self.ctx.get("drift") or {}
        if rep.get("recommendation") != "accept_update_code":
            return {"status": "refused", "message": f"recommendation is {rep.get('recommendation')!r}, not accept_update_code"}
        sync = self._plan("accept-sync", refresh_only=True)
        # Something else may have changed since the report. Only sync exactly what was reviewed.
        now = drift.interpret(self.runner.show_json(Path(sync["path"])), {"resource_changes": []}, "intentional", self.corpus)
        if now["items"] != rep["items"]:
            sync["policy"] = {**sync["policy"], "decision": "deny", "violations": sync["policy"]["violations"] + [
                {"rule": "P011", "message": "drift changed since it was reviewed; detect drift again", "address": None}]}
            self._save()
            self.audit.record("accept_refused", plan_id=sync["plan_id"], reason="drift changed since review")
            return {"status": "refused", "message": "the drift changed since it was reviewed; detect drift again"}
        self.ctx["tags_before_accept"] = iac.get_extra_tags(self.dir)
        self._save()
        patched = iac.accept_extra_tags(self.dir, rep["proposed_code_change"]["extra_tags"])
        self.trace.step("iac", "update_code_for_intentional_drift", output={"extra_tags": patched})
        self.audit.record("accept_proposed", plan_id=sync["plan_id"], requested_by=sync["requested_by"], extra_tags=patched)
        self._note("fix_requested", note="Drift was found. The requester wants to keep the change.", plan_id=sync["plan_id"])
        return {"status": "awaiting_approval", "plan": sync, "code_change": {"extra_tags": patched}}

    # ---- cleanup --------------------------------------------------------
    def cleanup(self, token: str | None) -> dict:
        """D7: destroy only with a separate authorization token (never via the normal approval)."""
        expected = os.environ.get(self.cfg.cleanup_token_env, "")
        if not expected or not token or not hmac.compare_digest(expected, token):
            self.audit.record("cleanup_denied", reason="missing or invalid cleanup authorization")
            return {"status": "denied", "message": f"set {self.cfg.cleanup_token_env} and pass the same token"}
        gone = self.runner.destroy_all()
        rec = {"status": "cleaned", "destroyed": gone, "authorized_by": "cleanup-token", "ts": self.cfg.clock()}
        self.audit.record("cleanup_completed", destroyed=gone)
        (self.dir / "evidence").mkdir(exist_ok=True)
        (self.dir / "evidence" / "cleanup-record.json").write_text(json.dumps(rec, indent=2), encoding="utf-8", newline="\n")
        return rec

    # ---- lab helpers and read models (used by the dashboard) -----------
    def lab_tamper_plan(self, plan_id: str) -> dict:
        """Lab helper for AC-03: alter a saved plan file after approval."""
        path = Path(self.ctx["plans"][plan_id]["path"])
        if self.runner.name != "sim":  # a real saved plan is binary: one extra byte is enough
            with open(path, "ab") as f:
                f.write(b"x")
            return {"status": "tampered", "changes_edited": 1}
        doc = json.loads(path.read_text(encoding="utf-8"))
        hit = 0
        for c in doc["plan"]["resource_changes"]:
            a = c["change"]["after"]
            if a and "tags" in a:
                a["tags"]["Owner"] = "attacker"
                hit += 1
        path.write_text(json.dumps(doc, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
        return {"status": "tampered", "changes_edited": hit}

    def snapshot(self) -> dict:
        pending = {h["address"] for h in self.ctx.get("drift_history", []) if h["resolution"] == "pending"}
        res = [{"drifted": r["address"] in pending, **r} for r in self.runner.resources()]
        return {"serial": self.runner.state_serial(), "resources": res}

    def overview(self) -> dict:
        spec = self.ctx["spec"]["request"]
        found = review.request_plan(self.ctx)
        return {"review": review.summary(self.run_id, self.ctx, (self.dir / "ctx.json").stat().st_mtime) | {
                    "request": review.latest_request(self.ctx), "history": self.ctx.get("history", []),
                    "request_plan_id": found["plan_id"] if found else None, "not_editable": review.why_not_editable(self.ctx)},
                "run_id": self.run_id, "request": spec, "latest_plan_id": self.ctx.get("latest_plan_id"),
                "plans": [{k: v[k] for k in ("plan_id", "kind", "mode", "summary", "digest", "cost", "changes", "requested_by", "drift")}
                          | {"origin": review.origin(v), "decision": v["policy"]["decision"], "violations": v["policy"]["violations"],
                             "approved": v["plan_id"] in self.ctx["approvals"],
                             "applied": v.get("applied", False), "rejected": v.get("rejected"),
                             "hold": v.get("hold"), "answers_hold": v.get("answers_hold"),
                             "changed_fields": v.get("changed_fields", []),
                             "expires_at": self.ctx["approvals"].get(v["plan_id"], {}).get("expires_at")}
                          for v in self.ctx["plans"].values()],
                "graph": self.ctx.get("graph"), "ai": self.ctx.get("ai", {}),
                "selection": self.ctx.get("selection"), "drift": self.ctx.get("drift"),
                "drift_history": self.ctx.get("drift_history", [])}
