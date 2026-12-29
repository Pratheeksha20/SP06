"""`python -m sp06 serve-aws REGION`: checks tools and the AWS account, asks for a yes, then uses real Terraform.

These checks only read. Resources are created later, and only from an approved plan.
"""
from __future__ import annotations

import getpass
import json
import os
import re
import shutil
import subprocess

MIN_TERRAFORM = (1, 6)


class NotReady(RuntimeError):
    pass


def _read(tool: str, *args) -> dict:
    path = shutil.which(tool)
    if not path:
        raise NotReady(f"{tool} is not installed, or PowerShell cannot find it")
    r = subprocess.run([path, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    if r.returncode != 0:
        raise NotReady(f"{tool} {args[0]} failed: {r.stderr.strip()[:300]}")
    return json.loads(r.stdout)


def check(region: str) -> str:
    """Returns the account ID of the current AWS login."""
    if not re.fullmatch(r"[a-z]{2}-[a-z]+-\d", region):
        raise NotReady("the region must look like us-east-1")
    version = _read("terraform", "version", "-json")["terraform_version"]
    if tuple(int(x) for x in re.findall(r"\d+", version)[:2]) < MIN_TERRAFORM:
        raise NotReady(f"Terraform {version} is too old; 1.6 or newer is needed")
    account = _read("aws", "sts", "get-caller-identity", "--output", "json")["Account"]
    print(f"Terraform {version} found.")
    return account


def prepare(region: str) -> bool:
    try:
        account = check(region)
    except (NotReady, subprocess.TimeoutExpired, KeyError, ValueError) as e:
        print(f"NOT READY: {e}\nNothing was started and nothing was created.")
        return False
    print(f"\nREAL AWS MODE\n  Account: ********{account[-4:]}\n  Region:  {region}")
    print("  An approved plan will create 1 VPC, 1 subnet and 1 private S3 bucket, all named sp06-...")
    print("  It cannot change resources that this project did not create.")
    if input("\nIs this your lab account? Type YES to continue: ").strip() != "YES":
        print("Stopped. Nothing was created.")
        return False
    token = getpass.getpass("Choose a cleanup password, needed later to delete the resources (hidden): ").strip()
    if len(token) < 8:
        print("Stopped: the cleanup password needs at least 8 characters. Nothing was created.")
        return False
    os.environ.update(SP06_BACKEND="terraform", SP06_ACCOUNT_ID=account, SP06_ALLOWED_REGIONS=region, SP06_CLEANUP_TOKEN=token)
    return True
