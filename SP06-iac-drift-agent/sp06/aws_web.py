"""The dashboard as an encrypted website on the EC2 instance.

  python -m sp06.aws_web sim           simulator, changes nothing in AWS
  python -m sp06.aws_web us-east-1     real AWS in that region, after a typed YES

The security group must allow port 443 from your own IP address only. The certificate is made on the instance,
so the browser shows a warning; compare the fingerprint that is printed here before you continue.
"""
from __future__ import annotations

import getpass
import os
import ssl
import subprocess
import sys
from pathlib import Path

from .aws_start import NotReady
from .aws_terminal import _metadata, check
from .config import ROOT

PORT = int(os.environ.get("SP06_WEB_PORT", "443"))


def certificate(ip: str, folder: Path) -> tuple[Path, Path, str]:
    """Makes a private key and a certificate for this address. Both stay on the instance (Git ignores the folder)."""
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    key, crt = folder / "web.key", folder / f"web-{ip}.crt"
    if not (key.exists() and crt.exists()):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "7", "-subj", f"/CN={ip}",
                        "-addext", f"subjectAltName=IP:{ip}", "-keyout", str(key), "-out", str(crt)], check=True, capture_output=True)
        key.chmod(0o600)
    import hashlib
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(crt.read_text())).hexdigest().upper()
    return key, crt, digest


def yes(question: str) -> bool:
    """Asks again after an empty line, because pasting a command often sends an extra Enter."""
    while True:
        a = input(question).strip().upper()
        if a in ("YES", "NO"):
            return a == "YES"
        print("Type YES or NO.")


def hidden(question: str, least: int) -> str:
    while True:
        a = getpass.getpass(question).strip()
        if len(a) >= least:
            return a
        print(f"It needs at least {least} characters.")


def connect_ai() -> None:
    from .ai import advisor, graph, model

    if not os.environ.get(model.KEY) and sys.stdin.isatty():
        key = getpass.getpass("Gemini API key (hidden; press Enter to run without AI): ").strip()
        if key:
            os.environ[model.KEY] = key  # kept in memory only, never written to disk
    print(f"Workflow: {graph.engine()}")
    if not os.environ.get(model.KEY):
        print("AI: off. Explanations use fixed rules.")
        return
    answer, info = model.ask(advisor.Draft, "Copy the region from DATA.", {"text": "region us-east-1"})
    print(f"AI: connected to {info['model']}" if answer else f"AI: not connected ({info['error']}). Fixed rules are used.")


def build(ip: str):
    """The same app, but it answers to this address only and marks the login cookie as HTTPS-only."""
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    from .api import app
    for m in app.user_middleware:
        if m.cls is TrustedHostMiddleware:
            m.kwargs["allowed_hosts"] = [ip]

    @app.middleware("http")
    async def secure_cookie(request, call_next):
        r = await call_next(request)
        if "set-cookie" in r.headers:
            r.headers["set-cookie"] += "; Secure"
        return r
    return app


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: python -m sp06.aws_web sim | REGION")
        return 2
    mode = sys.argv[1]
    try:
        ip = _metadata("meta-data/public-ipv4").strip()
    except OSError:
        print("NOT READY: this is not an EC2 instance with a public address.")
        return 2
    if mode == "sim":
        os.environ["SP06_BACKEND"] = "sim"
    else:
        try:
            account, role = check(mode)
        except (NotReady, subprocess.TimeoutExpired, KeyError, ValueError) as e:
            print(f"NOT READY: {e}\nNothing was started.")
            return 2
        print(f"\nREAL AWS\n  Account: ********{account[-4:]}\n  Region:  {mode}\n  Role:    {role}")
        if not yes("\nIs this your lab account? YES or NO: "):
            print("Stopped. Nothing was started.")
            return 2
        token = hidden("Choose a cleanup password, needed later to delete the resources (hidden): ", 8)
        os.environ.update(SP06_BACKEND="terraform", SP06_ACCOUNT_ID=account, SP06_ALLOWED_REGIONS=mode, SP06_CLEANUP_TOKEN=token)
    connect_ai()
    key, crt, digest = certificate(ip, ROOT / "runs" / "web")
    app = build(ip)
    print(f"\nOpen this address in your browser:\n\n  https://{ip}\n\nCertificate fingerprint (SHA-256) starts with:\n  {digest[:32]}\n"
          "\nLeave this running. Press Ctrl+C to stop the website.")
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT, ssl_keyfile=str(key), ssl_certfile=str(crt), log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
