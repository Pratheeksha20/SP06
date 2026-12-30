"""Lab settings. Quotas and guardrails live here, outside any LLM (NFR-04)."""
from __future__ import annotations

import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]

# Assumed S3 Standard list prices in USD per GB-month. Check them in the AWS Pricing Calculator before relying on them.
S3_USD_PER_GB = {"us-east-1": 0.023, "eu-west-1": 0.023, "ap-south-1": 0.025}
S3_USD_PER_GB_OTHER = 0.026


@dataclass
class Settings:
    runs_root: Path | None = None  # default: runs/ for the simulator, runs-aws/ for real AWS
    # The one sandbox account (NFR-02 binding). The default is a dummy number for the simulator.
    account_id: str = field(default_factory=lambda: os.environ.get("SP06_ACCOUNT_ID", "111122223333"))
    workspace: str = "lab"
    allowed_regions: tuple = field(default_factory=lambda: tuple(
        r.strip() for r in os.environ.get("SP06_ALLOWED_REGIONS", "us-east-1,eu-west-1").split(",") if r.strip()))
    allowed_environments: tuple = ("sandbox", "dev")
    lab_budget_cap_usd: float = 25.0          # provider-style lab quota
    max_resources: int = 10
    approval_ttl_seconds: int = 900
    approved_resource_types: tuple = (
        "aws_vpc", "aws_subnet", "aws_s3_bucket",
        "aws_s3_bucket_public_access_block",
        "aws_s3_bucket_server_side_encryption_configuration",
        "aws_s3_bucket_versioning",
    )
    required_tags: tuple = ("Owner", "Environment", "Project", "ManagedBy")
    cleanup_token_env: str = "SP06_CLEANUP_TOKEN"
    backend: str = field(default_factory=lambda: os.environ.get("SP06_BACKEND", "sim"))
    clock: Callable[[], float] = time.time

    def __post_init__(self) -> None:
        # Simulated and real runs must never share a folder: the AWS one holds the real Terraform state.
        default = ROOT / ("runs" if self.backend == "sim" else "runs-aws")
        self.runs_root = Path(self.runs_root or os.environ.get("SP06_RUNS_DIR") or default)

    def approval_key(self) -> bytes:
        env = os.environ.get("SP06_APPROVAL_KEY")
        if env:
            return env.encode()
        self.runs_root.mkdir(parents=True, exist_ok=True)
        p = self.runs_root / ".approval_key"
        if not p.exists():
            p.write_text(secrets.token_hex(32), encoding="utf-8", newline="\n")
            p.chmod(0o600)
        return p.read_text(encoding="utf-8").encode()
