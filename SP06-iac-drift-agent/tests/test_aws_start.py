import json

import pytest
from fastapi.testclient import TestClient

import sp06.api as api
from sp06 import aws_start
from sp06.config import Settings
from sp06.engine.real import TerraformRunner
from sp06.workflow import Workflow
from tests.conftest import REQ
from tests.test_api import people  # noqa: F401
from tests.test_fixes import real  # noqa: F401


@pytest.fixture
def tools(monkeypatch):
    for k in ("SP06_BACKEND", "SP06_ACCOUNT_ID", "SP06_ALLOWED_REGIONS", "SP06_CLEANUP_TOKEN"):
        monkeypatch.setenv(k, "before")
    answers = {"terraform": {"terraform_version": "1.9.8"}, "aws": {"Account": "222233334444"}}
    monkeypatch.setattr(aws_start, "_read", lambda tool, *a: answers[tool])
    monkeypatch.setattr(aws_start.getpass, "getpass", lambda p: "clean-me-up")
    return answers


def test_real_mode_starts_only_after_yes(tools, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda p: "yes please")
    assert aws_start.prepare("us-east-1") is False
    assert aws_start.os.environ["SP06_BACKEND"] == "before"
    monkeypatch.setattr("builtins.input", lambda p: "YES")
    assert aws_start.prepare("ap-south-1") is True
    cfg = Settings()
    assert (cfg.backend, cfg.account_id, cfg.allowed_regions) == ("terraform", "222233334444", ("ap-south-1",))
    assert "222233334444" not in capsys.readouterr().out


def test_old_terraform_and_bad_region_are_refused(tools):
    assert aws_start.prepare("mars") is False
    tools["terraform"]["terraform_version"] = "1.5.7"
    assert aws_start.prepare("us-east-1") is False


def test_simulated_and_real_runs_use_different_folders(monkeypatch):
    monkeypatch.delenv("SP06_RUNS_DIR", raising=False)
    assert Settings(backend="sim").runs_root.name == "runs"
    assert Settings(backend="terraform").runs_root.name == "runs-aws"


def test_failed_apply_is_recorded_and_needs_a_new_review(real, monkeypatch):  # noqa: F811
    wf = Workflow.create(real, REQ)
    b = wf.prepare()
    wf.approve(b["plan_id"])
    monkeypatch.setattr(TerraformRunner, "apply", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("VpcLimitExceeded")))
    r = wf.apply(b["plan_id"])
    assert r["code"] == "apply_failed" and r["new_plan"]["plan_id"] != b["plan_id"]
    assert any(e["event"] == "apply_blocked" and "VpcLimitExceeded" in json.dumps(e) for e in wf.audit.entries())


def test_terraform_error_is_shown_without_the_account(people, monkeypatch):  # noqa: F811
    def boom(*a, **k):
        raise RuntimeError("AccessDenied for 222233334444")
    monkeypatch.setattr(api.graph, "run", boom)
    c = TestClient(api.app, raise_server_exceptions=False, cookies=dict(people["requester"].cookies))
    r = c.post("/requests", json=REQ)
    assert r.status_code == 502 and "AccessDenied" in r.text and "222233334444" not in r.text
