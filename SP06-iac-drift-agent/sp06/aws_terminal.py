"""Real AWS from a terminal: `python -m sp06.aws_terminal us-east-1`, run on the EC2 instance.

It uses the same rules, plans and signed approvals as the dashboard. Every action asks for the login of a person
with the right role, and nobody can approve their own request.
"""
from __future__ import annotations

import getpass
import json
import os
import re
import secrets
import subprocess
import sys
import urllib.request

from . import auth, review
from .agents.architecture import SelectionError
from .agents.requirements import RequestError
from .ai import graph
from .aws_start import MIN_TERRAFORM, NotReady, _read
from .config import Settings
from .workflow import Workflow

METADATA = "http://169.254.169.254/latest/"


def _metadata(path: str) -> str:
    """Asks AWS about this instance. The address works only from inside the instance."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    ask = urllib.request.Request(METADATA + "api/token", method="PUT", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
    token = opener.open(ask, timeout=3).read().decode()
    return opener.open(urllib.request.Request(METADATA + path, headers={"X-aws-ec2-metadata-token": token}), timeout=3).read().decode()


def check(region: str) -> tuple[str, str]:
    """Returns the account ID and the name of the role on this instance. Changes nothing."""
    if not re.fullmatch(r"[a-z]{2}-[a-z]+-\d", region):
        raise NotReady("the region must look like us-east-1")
    version = _read("terraform", "version", "-json")["terraform_version"]
    if tuple(int(x) for x in re.findall(r"\d+", version)[:2]) < MIN_TERRAFORM:
        raise NotReady(f"Terraform {version} is too old; 1.6 or newer is needed")
    try:
        account = json.loads(_metadata("dynamic/instance-identity/document"))["accountId"]
    except OSError:
        raise NotReady("this does not look like an EC2 instance")
    try:
        role = _metadata("meta-data/iam/security-credentials/").split()[0]
    except (OSError, IndexError):
        raise NotReady("no IAM role is attached to this instance; attach sp06-app-role first")
    print(f"Terraform {version} found.")
    return account, role


def login(*roles: str) -> auth.User | None:
    print(f"  Sign in as: {' or '.join(roles)}")
    name = input("  User name: ").strip()
    try:
        _, user = auth.sessions.login(name, getpass.getpass("  Password (hidden): "))
    except Exception as e:
        print(f"  Refused: {getattr(e, 'detail', e)}")
        return None
    if user.role not in roles:
        print(f"  Refused: {name} is {user.role}.")
        return None
    return user


def latest(cfg: Settings) -> Workflow | None:
    files = sorted(cfg.runs_root.glob("req-*/ctx.json"), key=lambda p: p.stat().st_mtime_ns)
    runs = [w for w in (Workflow.load(cfg, f.parent.name) for f in files) if w.ctx["plans"]]
    return runs[-1] if runs else None


def show(wf: Workflow | None) -> None:
    if wf is None:
        print("  No request yet.")
        return
    p = wf.ctx["plans"][wf.ctx["latest_plan_id"]]
    print(f"  Request: {review.title(wf.ctx)} ({wf.run_id})\n  Status:  {review.status(wf.ctx)}")
    if review.waiting_fix(wf.ctx):
        print("  A drift fix is waiting for the approver.")
    if review.ready_to_apply(wf.ctx):
        print("  Approved and ready to apply.")
    print(f"  Newest plan: {p['plan_id']}, rules: {p['policy']['decision']}, cost: ${p['cost']['monthly_usd']:.2f} a month")
    for c in p["changes"]:
        print(f"    {'/'.join(c['actions']):8} {c['address']}")
    for v in p["policy"]["violations"]:
        print(f"    BLOCKED {v['rule']}: {v['message']}")
    if not p["changes"]:
        print("    no changes")
    print(f"  Fingerprint: {p['digest'][:32]}...")


def new_request(cfg: Settings, wf: Workflow | None) -> None:
    if wf and wf.runner.resources():
        print("  AWS resources from the last request still exist. Use 'Delete everything' first.")
        return
    user = login("requester")
    if not user:
        return
    title = input("  Title: ").strip()
    storage = input("  Expected storage in GB [20]: ").strip() or "20"
    print("  Making the plan. The first time takes a few minutes...")
    graph.run(cfg, "provision", user.name, new_id="req-" + secrets.token_hex(4), request={
        "title": title, "owner": user.name, "region": cfg.allowed_regions[0], "environment": "sandbox",
        "budget_usd_month": 20, "storage_gb": storage})
    show(latest(cfg))


def decide(cfg: Settings, wf: Workflow) -> None:
    show(wf)
    user = login("approver")
    if not user:
        return
    pid = wf.ctx["latest_plan_id"]
    answer = input("  Type ACCEPT, HOLD or REJECT: ").strip().upper()
    if answer == "ACCEPT":
        r = wf.approve(pid, user.name)
    elif answer in ("HOLD", "REJECT"):
        r = getattr(wf, answer.lower())(pid, user.name, input("  Reason: ").strip())
    else:
        print("  Nothing was decided.")
        return
    print(f"  Result: {r['status']}. {r.get('message', '')}")
    if r.get("new_plan"):
        print("  A new plan was made. It needs a new decision.")


def apply(cfg: Settings, wf: Workflow) -> None:
    if not review.ready_to_apply(wf.ctx):
        print("  Refused: the newest plan has no approval.")
        return
    show(wf)
    user = login("requester", "admin")
    if not user or input("  This changes real AWS. Type YES to apply: ").strip() != "YES":
        print("  Nothing was applied.")
        return
    print("  Applying...")
    r = graph.run(cfg, "apply", user.name, run_id=wf.run_id, plan_id=wf.ctx["latest_plan_id"])["result"]
    if r["status"] == "applied":
        print(f"  Applied. Second plan is empty: {r['verification']['plan_empty']}")
        for x in Workflow.load(cfg, wf.run_id).runner.resources():
            print(f"    {x['id']:45} {x['address']}")
    else:
        print(f"  Blocked: {r['code']}. {r.get('message', '')}")


def detect(cfg: Settings, wf: Workflow) -> None:
    if not wf.ctx.get("applied_spec"):
        print("  Apply a plan first.")
        return
    user = login("requester")
    if not user:
        return
    print("  Comparing AWS with the approved setup...")
    rep = graph.run(cfg, "drift", user.name, run_id=wf.run_id, intent="unknown")["result"]["report"]
    if not rep["drift_detected"]:
        print("  No drift was found.")
        return
    print("  DRIFT FOUND")
    for i in rep["items"]:
        print(f"    {i['address']}")
        for k in ("tag_added", "tag_changed", "tag_removed", "attr_changed", "deleted"):
            if i[k]:
                print(f"      {k.replace('_', ' ')}: {json.dumps(i[k])}")
    print("  A plan to restore the approved setup is ready. The approver decides next.")


def tamper(cfg: Settings, wf: Workflow) -> None:
    if login("requester", "admin"):
        wf.lab_tamper_plan(wf.ctx["latest_plan_id"])
        print("  The plan file was changed. Accept or Apply will now be refused.")


def delete_all(cfg: Settings, wf: Workflow) -> None:
    found = wf.runner.resources()
    if not found:
        print("  Nothing to delete.")
        return
    for x in found:
        print(f"    {x['id']:45} {x['address']}")
    user = login("admin")
    if not user or input("  Type DELETE to remove exactly these from AWS: ").strip() != "DELETE":
        print("  Nothing was deleted.")
        return
    token = os.environ[cfg.cleanup_token_env] = secrets.token_hex(16)  # the admin login above is the permission
    wf.actor = user.name
    r = wf.cleanup(token)
    print(f"  Result: {r['status']}. Left in the Terraform state: {len(wf.runner.resources())}")


MENU = [("Show the newest request and plan", None), ("New request", new_request), ("Accept, hold or reject", decide),
        ("Apply the approved plan", apply), ("Check for drift", detect), ("Tamper with the newest plan (test)", tamper),
        ("Delete everything this project created", delete_all)]


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: python -m sp06.aws_terminal REGION")
        return 2
    region = sys.argv[1]
    try:
        account, role = check(region)
    except (NotReady, subprocess.TimeoutExpired, KeyError, ValueError) as e:
        print(f"NOT READY: {e}\nNothing was created.")
        return 2
    print(f"\nREAL AWS\n  Account: ********{account[-4:]}\n  Region:  {region}\n  Role:    {role}")
    if input("\nIs this your lab account? Type YES to continue: ").strip() != "YES":
        print("Stopped. Nothing was created.")
        return 2
    cfg = Settings(backend="terraform", account_id=account, allowed_regions=(region,))
    while True:
        print("\n" + "\n".join(f"  {n}. {t}" for n, (t, _) in enumerate(MENU, 1)) + "\n  0. Quit")
        pick = input("Choose a number: ").strip()
        if pick == "0":
            print("AWS resources stay until you use 'Delete everything'. Keep the runs-aws folder until then.")
            return 0
        if not pick.isdigit() or not 1 <= int(pick) <= len(MENU):
            continue
        action = MENU[int(pick) - 1][1]
        try:
            wf = latest(cfg)
            if action is None:
                show(wf)
            elif wf is None and action is not new_request:
                print("  No request yet. Make a new request first.")
            else:
                action(cfg, wf)
        except RequestError as e:
            print(f"  Refused: {e}")
        except (SelectionError, RuntimeError, subprocess.TimeoutExpired) as e:
            print("  FAILED: " + re.sub(r"(?<!\d)\d{12}(?!\d)", "[account]", str(e))[:900])


if __name__ == "__main__":
    raise SystemExit(main())
