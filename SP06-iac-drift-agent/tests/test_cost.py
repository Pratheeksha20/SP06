import pytest

from sp06.agents.architecture import SelectionError
from sp06.workflow import Workflow
from tests.conftest import REQ
from tests.test_api import people  # noqa: F401


@pytest.mark.parametrize("gb,usd", [(20, 0.46), (100, 2.3), (500, 11.5)])
def test_cost_follows_the_storage_size(cfg, gb, usd):
    b = Workflow.create(cfg, {**REQ, "storage_gb": gb, "budget_usd_month": 20}).prepare()
    assert b["cost"]["monthly_usd"] == usd and b["policy"]["est_monthly_cost_usd"] == usd


def test_over_the_request_budget_is_refused_with_a_clear_message(cfg):
    with pytest.raises(SelectionError, match=r"\$23.00 a month, but the budget is \$20.00"):
        Workflow.create(cfg, {**REQ, "storage_gb": 1000, "budget_usd_month": 20}).prepare()


def test_over_the_lab_cap_is_denied_by_policy(cfg):
    b = Workflow.create(cfg, {**REQ, "storage_gb": 2000, "budget_usd_month": 100}).prepare()
    assert b["policy"]["decision"] == "deny" and "P004" in [v["rule"] for v in b["policy"]["violations"]]


def test_environments(people):  # noqa: F811
    c = people["requester"]
    assert c.post("/requests", json={**REQ, "environment": "dev"}).json()["plan"]["policy"]["decision"] == "allow"
    r = c.post("/requests", json={**REQ, "environment": "prod"})
    assert r.status_code == 409 and r.json()["detail"] == "Production is not allowed in this lab. Choose sandbox or dev."


def test_correcting_to_prod_keeps_the_old_request(people):  # noqa: F811
    c = people["requester"]
    rid = c.post("/requests", json=REQ).json()["run_id"]
    assert c.post(f"/runs/{rid}/change", json={**REQ, "environment": "prod"}).status_code == 409
    assert c.get(f"/runs/{rid}").json()["request"]["environment"] == "sandbox"
