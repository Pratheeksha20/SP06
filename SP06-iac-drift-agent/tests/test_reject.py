"""The approver can hold a plan to ask for changes, or reject it for good."""
from sp06.agents import iac
from sp06.engine import SimConsole
from sp06.workflow import Workflow
from tests.conftest import REQ
from tests.test_api import people  # noqa: F401
from tests.test_workflow import VPC, provisioned

WHY = "Use eu-west-1 and lower the budget"


def test_hold_correct_approve_apply(people):  # noqa: F811
    req, app, adm = people["requester"], people["approver"], people["admin"]
    rid = req.post("/requests", json=REQ).json()["run_id"]
    url = f"/runs/{rid}"
    for c in (req, adm):
        assert c.post(url + "/hold", json={"reason": WHY}).status_code == 403
        assert c.post(url + "/remove-hold", json={}).status_code == 403
        assert c.post(url + "/reject", json={"reason": WHY}).status_code == 403
    assert app.post(url + "/hold", json={"reason": " "}).json()["code"] == "reason_needed"
    first = app.post(url + "/hold", json={"reason": WHY}).json()
    assert first["status"] == "on_hold"
    assert app.post(url + "/approve", json={}).json()["code"] == "on_hold"
    assert req.post(url + "/apply", json={}).json()["code"] == "on_hold"
    fixed = req.post(url + "/change", json={**REQ, "region": "eu-west-1", "budget_usd_month": 10}).json()
    assert fixed["policy"]["decision"] == "allow" and fixed["plan_id"] != first["plan_id"]
    p = [p for p in app.get(url).json()["plans"] if p["plan_id"] == fixed["plan_id"]][0]
    assert p["answers_hold"]["reason"] == WHY and not p["approved"]
    assert {c["field"]: (c["old"], c["new"]) for c in p["changed_fields"]} == {
        "region": ("us-east-1", "eu-west-1"), "budget_usd_month": (REQ["budget_usd_month"], 10)}
    assert app.post(url + "/approve", json={"plan_id": first["plan_id"]}).json()["code"] == "on_hold"
    assert app.post(url + "/approve", json={}).json()["status"] == "approved"
    assert req.post(url + "/apply", json={}).json()["verification"]["plan_empty"]


def test_hold_can_be_removed_but_that_is_not_an_approval(cfg):
    wf = Workflow.create(cfg, REQ, actor="rita")
    b = wf.prepare()
    wf.approve(b["plan_id"], "arun")
    assert wf.hold(b["plan_id"], "arun", WHY)["approval_revoked"] is True
    assert wf.remove_hold(b["plan_id"], "arun")["status"] == "awaiting_approval"
    assert wf.apply(b["plan_id"])["code"] == "no_approval"
    assert wf.approve(b["plan_id"], "arun")["status"] == "approved"
    assert wf.remove_hold(b["plan_id"], "arun")["code"] == "not_on_hold"


def test_a_correction_that_breaks_a_rule_can_be_corrected_again(cfg):
    wf = Workflow.create(cfg, REQ, actor="rita")
    b = wf.prepare()
    wf.hold(b["plan_id"], "arun", WHY)
    bad = wf.change_request({**REQ, "region": "ap-south-1"})
    assert bad["policy"]["decision"] == "deny" and bad["answers_hold"]["reason"] == WHY
    good = wf.change_request({**REQ, "region": "eu-west-1"})
    assert good["policy"]["decision"] == "allow" and good["answers_hold"]["reason"] == WHY
    assert [c["field"] for c in good["changed_fields"]] == ["region"]


def test_held_plan_can_still_be_rejected(cfg):
    wf = Workflow.create(cfg, REQ, actor="rita")
    b = wf.prepare()
    wf.hold(b["plan_id"], "arun", WHY)
    assert wf.reject(b["plan_id"], "arun", WHY)["status"] == "rejected"
    assert wf.remove_hold(b["plan_id"], "arun")["code"] == "not_on_hold"


def test_rejected_request_is_closed(people):  # noqa: F811
    req, app = people["requester"], people["approver"]
    rid = req.post("/requests", json=REQ).json()["run_id"]
    assert app.post(f"/runs/{rid}/reject", json={"reason": WHY}).json()["status"] == "rejected"
    assert app.post(f"/runs/{rid}/approve", json={}).json()["code"] == "plan_rejected"
    assert req.post(f"/runs/{rid}/apply", json={}).json()["code"] == "plan_rejected"
    r = req.post(f"/runs/{rid}/change", json={**REQ, "region": "eu-west-1"})
    assert r.status_code == 409 and "closed" in r.json()["detail"]
    assert req.post("/requests", json={**REQ, "region": "eu-west-1"}).json()["plan"]["policy"]["decision"] == "allow"


def test_reject_takes_back_an_unused_approval(cfg):
    wf = Workflow.create(cfg, REQ, actor="rita")
    b = wf.prepare()
    wf.approve(b["plan_id"], "arun")
    assert wf.reject(b["plan_id"], "arun", WHY)["approval_revoked"] is True
    assert wf.apply(b["plan_id"])["code"] == "plan_rejected"
    assert SimConsole(wf.dir).known_addresses() == []


def test_applied_or_old_plans_cannot_be_rejected(cfg):
    wf = provisioned(cfg)
    first = next(iter(wf.ctx["plans"]))
    assert wf.reject(first, "arun", WHY)["code"] == "already_applied"
    b = wf.detect_drift()
    assert wf.reject(b["refresh_plan"]["plan_id"], "arun", WHY)["code"] == "not_latest"


def test_rejecting_keep_the_change_undoes_the_code_edit(cfg):
    wf = provisioned(cfg)
    SimConsole(wf.dir).set_tag(VPC, "CostCenter", "1")
    wf.detect_drift("intentional")
    pid = wf.accept_drift()["plan"]["plan_id"]
    assert iac.get_extra_tags(wf.dir) != {}
    wf.reject(pid, "arun", WHY)
    assert iac.get_extra_tags(wf.dir) == {}
    assert wf.detect_drift()["restore_plan"]["summary"] == {"update": 1}


def test_rejected_change_goes_back_to_what_is_running(cfg):
    wf = provisioned(cfg)
    b = wf.change_request({**REQ, "owner": "someone"})
    assert b["policy"]["decision"] == "allow" and b["summary"]
    wf.reject(b["plan_id"], "arun", WHY)
    assert wf.spec.request.owner == REQ["owner"] and wf.detect_drift()["restore_plan"]["summary"] == {}


def test_newest_request_opens_first_after_a_reload(people):  # noqa: F811
    c = people["requester"]
    for budget in (20, 11, 12, 13):
        rid = c.post("/requests", json={**REQ, "budget_usd_month": budget}).json()["run_id"]
        assert c.get("/runs").json()[-1]["run_id"] == rid
