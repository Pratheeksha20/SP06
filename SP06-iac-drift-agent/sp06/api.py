"""FastAPI surface. Bound to 127.0.0.1 by `python -m sp06 serve`."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import auth, review
from .auth import User, current_user, require
from .agents.architecture import SelectionError
from .agents import requirements
from .agents.requirements import RequestError
from .ai import advisor, graph, model
from .catalog import Corpus
from .config import S3_USD_PER_GB, S3_USD_PER_GB_OTHER, Settings
from .engine import SimConsole
from .redact import redact
from .validator import independent_validate
from .workflow import RequestClosed, Workflow

app = FastAPI(title="SP-06 IaC provisioning and drift agent", version="2.0.0")
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
Requester, Approver = Depends(require("requester")), Depends(require("approver"))
Operator, Admin = Depends(require("requester", "admin")), Depends(require("admin"))
SignedIn = Depends(current_user)
cfg = Settings()
corpus = Corpus()
STATIC = Path(__file__).parent / "static"


@app.exception_handler(RuntimeError)
async def tool_error(request: Request, e: RuntimeError):
    """Shows why Terraform failed, without account numbers or keys."""
    return JSONResponse({"detail": re.sub(r"\d{12}", "[account]", str(redact(str(e))))[:400]}, status_code=502)


@app.middleware("http")
async def same_origin_only(request: Request, call_next):
    """Stops another web page from using a signed-in browser."""
    origin = request.headers.get("origin")
    if request.method not in ("GET", "HEAD") and origin and origin.split("://", 1)[-1] != request.headers.get("host"):
        return Response("cross-site request refused", status_code=403)
    return await call_next(request)


def _wf(run_id: str, user: User | None = None) -> Workflow:
    if not re.fullmatch(r"req-[0-9a-f]{8}", run_id):
        raise HTTPException(404, "unknown run")
    try:
        wf = Workflow.load(cfg, run_id)
        wf.actor = user.name if user else None
        return wf
    except KeyError:
        raise HTTPException(404, "unknown run")


class ApproveBody(BaseModel):
    plan_id: str | None = None
    remarks: str = ""


class ApplyBody(BaseModel):
    plan_id: str | None = None


class DriftBody(BaseModel):
    intent: str = "unknown"


class TagBody(BaseModel):
    address: str
    key: str
    value: str


class CleanupBody(BaseModel):
    token: str | None = None


@app.get("/health")
def health():
    return {"status": "ok", "backend": cfg.backend}


class LoginBody(BaseModel):
    name: str
    password: str


@app.post("/login")
def login(body: LoginBody, response: Response):
    token, user = auth.sessions.login(body.name, body.password)
    response.set_cookie(auth.COOKIE, token, httponly=True, samesite="strict", max_age=auth.SESSION_SECONDS)
    return {"name": user.name, "role": user.role}


@app.post("/logout")
def logout(request: Request, response: Response):
    auth.sessions.logout(request.cookies.get(auth.COOKIE))
    response.delete_cookie(auth.COOKIE)
    return {"status": "signed out"}


@app.get("/me")
def me(user: User = SignedIn):
    return {"name": user.name, "role": user.role, "account": cfg.account_id, "backend": cfg.backend, "regions": cfg.allowed_regions,
            "s3_usd_per_gb": S3_USD_PER_GB, "s3_usd_per_gb_other": S3_USD_PER_GB_OTHER,
            "engine": graph.engine(), "ai": model.model_name() if os.environ.get(model.KEY) else "off"}


@app.get("/catalog/search")
def catalog_search(q: str, kind: str | None = None, user: User = SignedIn):
    return corpus.search(q, kind=kind, k=5)


def _all_runs() -> dict[str, dict]:
    """Every request that has a plan, oldest change first."""
    if not cfg.runs_root.exists():
        return {}
    files = sorted(cfg.runs_root.glob("req-*/ctx.json"), key=lambda p: p.stat().st_mtime_ns)
    found = {p.parent.name: json.loads(p.read_text(encoding="utf-8")) for p in files}
    return {rid: ctx for rid, ctx in found.items() if ctx["plans"]}


@app.get("/requests")
def request_list(user: User = SignedIn):
    """Dashboard rows and the notifications for this user."""
    runs = _all_runs()
    rows = [review.summary(rid, ctx, (cfg.runs_root / rid / "ctx.json").stat().st_mtime) for rid, ctx in runs.items()]
    return {"requests": rows, "notifications": review.notifications(
        list(runs.items()), user.name, user.role, review.seen_at(cfg.runs_root, user.name))}


@app.post("/notifications/seen")
def notifications_seen(user: User = Depends(require("requester", "approver", "admin"))):
    review.mark_seen(cfg.runs_root, user.name, cfg.clock())
    return {"status": "seen"}


@app.post("/requests")
def submit(body: dict, user: User = Requester):
    try:
        new_id = requirements.run(body).request_id  # the same request always gets the same ID
        old = _all_runs().get(new_id)
        if old:
            if review.status(old) != "rejected":
                raise HTTPException(409, f"An identical request already exists: {new_id}. Open it from the dashboard.")
            new_id = "req-" + secrets.token_hex(4)
        out = graph.run(cfg, "provision", user.name, request=body, new_id=new_id)
        return {"run_id": out["run_id"], "plan": out["result"], "status": out["status"], "path": out["path"]}
    except RequestError as e:
        raise HTTPException(422, e.errors)
    except SelectionError as e:
        raise HTTPException(409, str(e))


@app.post("/runs/{run_id}/approve")
def approve(run_id: str, body: ApproveBody, user: User = Approver):
    wf = _wf(run_id, user)
    if body.plan_id and body.plan_id != wf.ctx["latest_plan_id"] and not wf.ctx["plans"].get(body.plan_id, {}).get("hold"):
        return {"status": "refused", "code": "not_latest", "message": "a newer plan exists; review that one"}
    return wf.approve(body.plan_id, user.name, body.remarks)


class RejectBody(BaseModel):
    plan_id: str | None = None
    reason: str = ""


@app.post("/runs/{run_id}/hold")
def hold(run_id: str, body: RejectBody, user: User = Approver):
    return _wf(run_id, user).hold(body.plan_id, user.name, body.reason)


@app.post("/runs/{run_id}/remove-hold")
def remove_hold(run_id: str, body: ApproveBody, user: User = Approver):
    return _wf(run_id, user).remove_hold(body.plan_id, user.name)


@app.post("/runs/{run_id}/reject")
def reject(run_id: str, body: RejectBody, user: User = Approver):
    return _wf(run_id, user).reject(body.plan_id, user.name, body.reason)


@app.post("/runs/{run_id}/apply")
def apply(run_id: str, body: ApplyBody, user: User = Operator):
    wf = _wf(run_id, user)
    return graph.run(cfg, "apply", user.name, run_id=run_id, plan_id=body.plan_id or wf.ctx["latest_plan_id"])["result"]


@app.post("/runs/{run_id}/drift/detect")
def drift_detect(run_id: str, body: DriftBody, user: User = Requester):
    _wf(run_id, user)
    return graph.run(cfg, "drift", user.name, run_id=run_id, intent=body.intent)["result"]


class DraftBody(BaseModel):
    text: str


@app.post("/ai/draft-request")
def draft_request(body: DraftBody, user: User = Requester):
    """Only fills in the form. Nothing is created until a person checks and submits it."""
    return advisor.draft_request(body.text)


@app.post("/runs/{run_id}/explain")
def explain_again(run_id: str, user: User = Depends(require("requester", "approver"))):
    """Asks the AI once more, for example after a network problem. It only writes the explanation."""
    wf = _wf(run_id, user)
    plan = wf.ctx["plans"][wf.ctx["latest_plan_id"]]
    return advisor.explain(cfg, wf, plan["plan_id"], with_drift=review.origin(plan) in review.FIX_KINDS)


@app.post("/runs/{run_id}/drift/accept")
def drift_accept(run_id: str, user: User = Requester):
    return _wf(run_id, user).accept_drift()


@app.post("/runs/{run_id}/sandbox/console-tag")
def console_tag(run_id: str, body: TagBody, user: User = Operator):
    """Lab helper that plays the operator making a manual console change."""
    _sim_only()
    wf = _wf(run_id, user)
    try:
        SimConsole(wf.dir).set_tag(body.address, body.key, body.value)
    except KeyError:
        raise HTTPException(404, "unknown resource address")
    return {"status": "changed", "address": body.address}


@app.get("/runs/{run_id}/trace")
def trace(run_id: str, user: User = SignedIn):
    return _wf(run_id).trace.items()


@app.get("/runs/{run_id}/audit")
def audit(run_id: str, user: User = SignedIn):
    return _wf(run_id).audit.entries()


@app.get("/runs/{run_id}/validate")
def validate(run_id: str, user: User = SignedIn):
    return independent_validate(_wf(run_id).dir)


@app.post("/runs/{run_id}/cleanup")
def cleanup(run_id: str, body: CleanupBody, user: User = Admin):
    return _wf(run_id, user).cleanup(body.token)


# ---- dashboard + read models ---------------------------------------------
@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/catalog")
def catalog_all(user: User = SignedIn):
    return [d for d in corpus.docs]


@app.get("/runs")
def runs(user: User = SignedIn):
    out = []
    for p in sorted(cfg.runs_root.glob("req-*/ctx.json"), key=lambda p: p.stat().st_mtime_ns) if cfg.runs_root.exists() else []:
        ctx = json.loads(p.read_text(encoding="utf-8"))
        out.append({"run_id": p.parent.name, "owner": ctx["spec"]["request"]["owner"],
                    "environment": ctx["spec"]["request"]["environment"], "plans": len(ctx["plans"])})
    return out


@app.get("/runs/{run_id}")
def run_overview(run_id: str, user: User = SignedIn):
    return _wf(run_id).overview()


@app.get("/runs/{run_id}/resources")
def resources(run_id: str, user: User = SignedIn):
    return _wf(run_id).snapshot()


@app.get("/runs/{run_id}/drift/history")
def drift_history(run_id: str, user: User = SignedIn):
    return _wf(run_id).ctx.get("drift_history", [])


@app.post("/runs/{run_id}/change")
def change(run_id: str, body: dict, user: User = Requester):
    if why := review.why_not_editable(_wf(run_id).ctx):
        raise HTTPException(409, why)
    try:
        return graph.run(cfg, "change", user.name, run_id=run_id, request=body)["result"]
    except RequestError as e:
        raise HTTPException(422, e.errors)
    except (SelectionError, RequestClosed) as e:
        raise HTTPException(409, str(e))


@app.post("/runs/{run_id}/sandbox/tamper-plan")
def tamper(run_id: str, body: ApplyBody, user: User = Operator):
    wf = _wf(run_id, user)
    return wf.lab_tamper_plan(body.plan_id or wf.ctx["latest_plan_id"])


@app.delete("/runs/{run_id}")
def reset(run_id: str, user: User = Admin):
    if not re.fullmatch(r"req-[0-9a-f]{8}", run_id):
        raise HTTPException(400, "bad run id")
    if cfg.backend != "sim" and _wf(run_id).runner.resources():
        raise HTTPException(409, "AWS resources still exist; run cleanup first, or their state would be lost")
    target = (cfg.runs_root / run_id).resolve()
    if cfg.runs_root.resolve() not in target.parents:
        raise HTTPException(400, "bad path")
    shutil.rmtree(target, ignore_errors=True)
    return {"status": "reset"}


def _sim_only() -> None:
    if cfg.backend != "sim":
        raise HTTPException(409, "lab helper for the simulator only; make this change in the AWS console")


class AttrBody(BaseModel):
    address: str
    attr: str
    value: bool | str | int


class AddrBody(BaseModel):
    address: str


@app.post("/runs/{run_id}/sandbox/console-attr")
def console_attr(run_id: str, body: AttrBody, user: User = Operator):
    """Lab helper: operator flips a setting (for example disables S3 public access block) by hand."""
    _sim_only()
    try:
        SimConsole(_wf(run_id, user).dir).set_attr(body.address, body.attr, body.value)
    except KeyError:
        raise HTTPException(404, "unknown resource address")
    return {"status": "changed"}


@app.post("/runs/{run_id}/sandbox/console-delete")
def console_delete(run_id: str, body: AddrBody, user: User = Operator):
    """Lab helper: operator deletes a resource by hand."""
    _sim_only()
    try:
        SimConsole(_wf(run_id, user).dir).delete_resource(body.address)
    except KeyError:
        raise HTTPException(404, "unknown resource address")
    return {"status": "deleted"}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)
