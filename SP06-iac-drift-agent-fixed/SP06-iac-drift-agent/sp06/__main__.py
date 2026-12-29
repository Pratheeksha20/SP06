import getpass
import os
import sys

from .cli import run_demo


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
    if answer:
        print(f"AI: connected to {info['model']} ({info['ms']} ms)")
    else:
        print(f"AI: not connected ({info['error']}). Explanations use fixed rules.")


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "demo"
    if cmd == "demo":
        return 0 if run_demo() else 1
    if cmd == "serve":
        import uvicorn
        connect_ai()
        uvicorn.run("sp06.api:app", host="127.0.0.1", port=8006)
        return 0
    if cmd == "mcp":
        from .ai.mcp_server import main as serve_mcp
        serve_mcp()
        return 0
    if cmd == "adduser" and len(sys.argv) == 4:
        from .auth import add_user_interactive
        return add_user_interactive(sys.argv[2], sys.argv[3])
    print("usage: python -m sp06 [demo | serve | mcp | adduser NAME requester|approver|admin]")
    return 2


raise SystemExit(main())
