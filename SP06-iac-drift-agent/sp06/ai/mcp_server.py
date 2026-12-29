"""Read-only MCP server (stdio). Start it with `python -m sp06 mcp`.

It has six tools, and none of them can change anything. Approve and apply are not here on purpose.
"""
from __future__ import annotations

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from ..config import Settings
from .evidence import Evidence

READ_ONLY = ToolAnnotations(read_only_hint=True)


def build(cfg: Settings) -> MCPServer:
    ev, server = Evidence(cfg), MCPServer("planproof-readonly")

    @server.tool(annotations=READ_ONLY)
    def list_approved_modules() -> list[dict]:
        """List the approved Terraform modules with their cost and allowed environments."""
        return ev.list_approved_modules()

    @server.tool(annotations=READ_ONLY)
    def read_request(run_id: str) -> dict:
        """Read the request behind a run."""
        return ev.read_request(run_id)

    @server.tool(annotations=READ_ONLY)
    def read_plan_summary(run_id: str, plan_id: str | None = None) -> dict:
        """Read a redacted plan summary. Without plan_id, it uses the newest plan."""
        return ev.read_plan_summary(run_id, plan_id)

    @server.tool(annotations=READ_ONLY)
    def read_drift_evidence(run_id: str) -> dict:
        """Read what drifted: old and new values, and the rule-based decision."""
        return ev.read_drift_evidence(run_id)

    @server.tool(annotations=READ_ONLY)
    def read_policy_results(run_id: str, plan_id: str | None = None) -> dict:
        """Read the policy decision and violations of a plan."""
        return ev.read_policy_results(run_id, plan_id)

    @server.tool(annotations=READ_ONLY)
    def search_documents(query: str) -> list[dict]:
        """Search the module guide and runbooks. Results carry a document ID and version to cite."""
        return ev.search_documents(query)

    return server


def main() -> None:
    build(Settings()).run()
