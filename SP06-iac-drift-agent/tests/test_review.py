"""Statuses, history and notifications for the Accept, Hold and Reject workflow."""
import pytest

from sp06 import review
from sp06.engine import SimConsole
from sp06.workflow import Workflow
from tests.conftest import REQ
from tests.test_api import people  # noqa: F401
from tests.test_workflow import VPC, provisioned

WHY = "Lower the storage to 100 GB"


def row(c, rid):
    return [r for r in c.get("/requests").json()["requests"] if r["run_id"] == rid][0]


def actions(c):
    return [n["action"] for n in c.get("/requests").json()["notifications"]]


def test_hold_resubmit_accept(people):  # noqa: F811
    req, app = people["requester"], people["approver"]
    rid = req.post("/requests", json={**REQ, "title": "Course storage", "storage_gb": 500}).json()["run_id"]
    assert (row(app, rid)["status"], row(app, rid)["title"]) == ("pending", "Course storage")
    assert actions(app) == ["submitted"] and actions(req) == []
    assert req.post(f"/runs/{rid}/change", json=REQ).status_code == 409  # no edits while it is being reviewed
    app.post(f"/runs/{rid}/hold", json={"reason": WHY})
    assert row(req, rid)["status"] == "on_hold" and actions(req) == ["held"]
    req.post(f"/runs/{rid}/change", json={**REQ, "title": "Course storage", "storage_gb": 100})
    assert row(app, rid)["status"] == "pending" and row(app, rid)["revision"] == 2 and actions(app)[0] == "resubmitted"
    app.post(f"/runs/{rid}/approve", json={"remarks": "Good now"})
    assert row(req, rid)["status"] == "approved" and actions(req)[0] == "approved"
    h = req.get(f"/runs/{rid}").json()["review"]["history"]
    assert [x["action"] for x in h] == ["submitted", "held", "resubmitted", "approved"]
    assert (h[1]["note"], h[3]["note"], h[3]["by"]) == (WHY, "Good now", "arun")
    assert [x["request"]["storage_gb"] for x in h if "request" in x] == [500, 100]


def test_reading_notifications(people):  # noqa: F811
    req, app = people["requester"], people["approver"]
    req.post("/requests", json=REQ)
    assert app.get("/requests").json()["notifications"][0]["unread"]
    app.post("/notifications/seen")
    assert not app.get("/requests").json()["notifications"][0]["unread"]


def test_same_request_twice_is_not_a_second_request(people):  # noqa: F811
    req, app = people["requester"], people["approver"]
    rid = req.post("/requests", json=REQ).json()["run_id"]
    assert req.post("/requests", json=REQ).status_code == 409
    app.post(f"/runs/{rid}/reject", json={"reason": WHY})
    assert row(req, rid)["status"] == "rejected"
    again = req.post("/requests", json=REQ).json()["run_id"]
    assert again != rid and row(req, rid)["status"] == "rejected"  # the old one keeps its history


def test_correction_blocked_by_a_rule_stays_on_hold(cfg):
    wf = Workflow.create(cfg, REQ, actor="rita")
    wf.hold(wf.prepare()["plan_id"], "arun", WHY)
    wf.change_request({**REQ, "region": "ap-south-1"})
    assert review.status(wf.ctx) == "on_hold" and review.why_not_editable(wf.ctx) is None


def test_revision_of_an_approved_request(cfg):
    wf = provisioned(cfg)
    b = wf.change_request({**REQ, "owner": "someone"})
    assert review.status(wf.ctx) == "pending"
    wf.reject(b["plan_id"], "arun", WHY)
    assert review.status(wf.ctx) == "approved" and review.latest_request(wf.ctx)["owner"] == REQ["owner"]
    wf.change_request({**REQ, "want_storage": False})  # denied by policy
    assert review.status(wf.ctx) == "approved" and review.latest_request(wf.ctx)["want_storage"] is True


def test_new_revision_cancels_an_unused_approval(cfg):
    wf = Workflow.create(cfg, REQ, actor="rita")
    old = wf.prepare()["plan_id"]
    wf.approve(old, "arun")
    wf.change_request({**REQ, "storage_gb": 30})
    assert wf.apply(old)["code"] == "no_approval" and SimConsole(wf.dir).known_addresses() == []


@pytest.mark.parametrize("tamper", [False, True])
def test_drift_fix_waits_for_the_approver(cfg, tamper):
    wf = provisioned(cfg)
    SimConsole(wf.dir).set_tag(VPC, "Owner", "mallory")
    pid = wf.detect_drift()["restore_plan"]["plan_id"]
    assert review.waiting_fix(wf.ctx) and review.status(wf.ctx) == "approved"
    assert wf.hold(pid, "arun", WHY)["code"] == "not_a_request"
    if tamper:
        wf.lab_tamper_plan(pid)
        pid = wf.approve(pid, "arun")["new_plan"]["plan_id"]
        assert review.waiting_fix(wf.ctx)
    wf.approve(pid, "arun")
    assert review.ready_to_apply(wf.ctx) and wf.apply(pid)["status"] == "applied"


def test_expired_approval_goes_back_to_pending(cfg):
    now = [1000.0]
    cfg.clock = lambda: now[0]
    wf = Workflow.create(cfg, REQ, actor="rita")
    pid = wf.prepare()["plan_id"]
    wf.approve(pid, "arun")
    now[0] += cfg.approval_ttl_seconds + 1
    assert wf.apply(pid)["code"] == "expired" and review.status(wf.ctx) == "pending"
    assert wf.ctx["history"][-1]["action"] == "new_review"


def test_requests_from_older_versions_still_open(people, tmp_path):  # noqa: F811
    import json
    req = people["requester"]
    rid = req.post("/requests", json=REQ).json()["run_id"]
    f = tmp_path / "runs" / rid / "ctx.json"
    ctx = json.loads(f.read_text(encoding="utf-8"))
    del ctx["history"], ctx["spec"]["request"]["title"], ctx["spec"]["request"]["storage_gb"]
    f.write_text(json.dumps(ctx), encoding="utf-8")
    assert row(req, rid)["title"] == "Sandbox network and storage in us-east-1"
    assert req.get(f"/runs/{rid}").json()["review"]["history"] == []
