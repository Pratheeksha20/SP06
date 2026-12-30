"""The approver can send a plan back with a reason, and the requester corrects it."""
from sp06.agents import iac
from sp06.engine import SimConsole
from sp06.workflow import Workflow
from tests.conftest import REQ
from tests.test_api import people  # noqa: F401
from tests.test_workflow import VPC, provisioned

WHY = "Use eu-west-1 and lower the budget"


def test_reject_correct_approve_apply(people):  # noqa: F811
    req, app, adm = people["requester"], people["approver"], people["admin"]
    rid = req.post("/requests", json=REQ).json()["run_id"]
    url = f"/runs/{rid}"
    assert req.post(url + "/reject", json={"reason": WHY}).status_code == 403
    assert adm.post(url + "/reject", json={"reason": WHY}).status_code == 403
    assert app.post(url + "/reject", json={"reason": " "}).json()["code"] == "reason_needed"
    first = app.post(url + "/reject", json={"reason": WHY}).json()
    assert first["status"] == "rejected"
    p = [p for p in req.get(url).json()["plans"] if p["plan_id"] == first["plan_id"]][0]
    assert (p["rejected"]["by"], p["rejected"]["reason"]) == ("arun", WHY)
    assert app.post(url + "/approve", json={}).json()["code"] == "plan_rejected"
    assert req.post(url + "/apply", json={}).json()["code"] == "plan_rejected"
    fixed = req.post(url + "/change", json={**REQ, "region": "eu-west-1", "budget_usd_month": 10}).json()
    assert fixed["policy"]["decision"] == "allow" and fixed["plan_id"] != first["plan_id"]
    o = req.get(url).json()
    assert o["request"]["region"] == "eu-west-1" and o["graph"]["path"] == ["change", "explain"]
    assert app.post(url + "/approve", json={"plan_id": first["plan_id"]}).json()["code"] == "plan_rejected"
    assert app.post(url + "/approve", json={}).json()["status"] == "approved"
    assert req.post(url + "/apply", json={}).json()["verification"]["plan_empty"]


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
