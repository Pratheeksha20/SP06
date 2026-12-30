"""The six roles as one LangGraph workflow.

provision: requirements -> architecture -> iac -> policy -> explain -> stop and wait for a person
change:    change -> explain -> stop and wait for a person
drift:     drift -> explain -> stop and wait for a person
apply:     execution -> stop

The route is chosen by code from `task` and the policy result, never by the AI. The graph always stops before
approval. The apply route starts only when a signed-in person calls it, and execution checks the signed approval again.
"""
from __future__ import annotations

import importlib.metadata as md
import os
import uuid
from typing import TypedDict

from ..config import Settings
from ..workflow import Workflow
from . import advisor

os.environ.setdefault("LANGGRAPH_STRICT_MSGPACK", "true")  # checkpoints may only hold plain data


class State(TypedDict, total=False):
    task: str
    request: dict
    new_id: str | None
    actor: str
    run_id: str
    plan_id: str | None
    intent: str
    status: str
    path: list[str]
    result: dict


def nodes(cfg: Settings) -> dict:
    def load(s: State) -> Workflow:
        wf = Workflow.load(cfg, s["run_id"])
        wf.actor = s["actor"]
        return wf

    def step(name, fn):
        return lambda s: {**fn(s), "path": s.get("path", []) + [name]}

    def requirements(s):
        return {"run_id": Workflow.create(cfg, s["request"], s["actor"], s.get("new_id")).run_id, "status": "investigating"}

    def architecture(s):
        load(s).design()
        return {}

    def iac(s):
        load(s).generate()
        return {}

    def policy(s):
        b = load(s).initial_plan()
        ok = b["policy"]["decision"] == "allow"
        return {"plan_id": b["plan_id"], "result": b, "status": "awaiting_approval" if ok else "escalated"}

    def change(s):
        b = load(s).change_request(s["request"])
        ok = b["policy"]["decision"] == "allow"
        return {"plan_id": b["plan_id"], "result": b, "status": "awaiting_approval" if ok else "escalated"}

    def drift(s):
        d = load(s).detect_drift(s["intent"])
        rec = d["report"]["recommendation"]
        status = {"no_drift": "completed", "manual_review": "escalated"}.get(rec, "awaiting_approval")
        return {"plan_id": d["restore_plan"]["plan_id"], "result": d, "status": status}

    def explain(s):
        advisor.explain(cfg, load(s), s["plan_id"], with_drift=s["task"] == "drift")
        return {}

    def execution(s):
        r = load(s).apply(s.get("plan_id"))
        done = r["status"] == "applied" and r["verification"]["plan_empty"]
        return {"result": r, "status": "completed" if done else "awaiting_approval" if r.get("new_plan") else "escalated"}

    return {f.__name__: step(f.__name__, f) for f in (requirements, architecture, iac, policy, change, drift, explain, execution)}


START_NODE = {"provision": "requirements", "change": "change", "drift": "drift", "apply": "execution"}
EDGES = {"requirements": "architecture", "architecture": "iac", "iac": "policy", "policy": "explain", "change": "explain", "drift": "explain"}
LAST = ("explain", "execution")


def first_node(state: State) -> str:
    return START_NODE[state["task"]]


def build(cfg: Settings, checkpointer=None):
    from langgraph.graph import END, START, StateGraph

    g = StateGraph(State)
    for name, fn in nodes(cfg).items():
        g.add_node(name, fn)
    g.add_conditional_edges(START, first_node, {n: n for n in START_NODE.values()})
    for a, b in EDGES.items():
        g.add_edge(a, b)
    for n in LAST:
        g.add_edge(n, END)
    return g.compile(checkpointer=checkpointer)


def engine() -> str:
    try:
        import langgraph.checkpoint.sqlite  # noqa: F401
        import langgraph.graph  # noqa: F401
        return f"LangGraph {md.version('langgraph')}"
    except Exception:
        return "plain Python (LangGraph is not installed)"


def _plain(cfg: Settings, state: State) -> State:
    """Same steps in the same order, so that a missing package never stops the safety checks."""
    table, name = nodes(cfg), first_node(state)
    while name:
        state = {**state, **table[name](state)}
        name = EDGES.get(name)
    return state


def run(cfg: Settings, task: str, actor: str, **inputs) -> State:
    state: State = {"task": task, "actor": actor, "status": "received", "path": [], **inputs}
    used, run_key = engine(), uuid.uuid4().hex
    if used.startswith("LangGraph"):
        from langgraph.checkpoint.sqlite import SqliteSaver

        cfg.runs_root.mkdir(parents=True, exist_ok=True)
        with SqliteSaver.from_conn_string(str(cfg.runs_root / "checkpoints.sqlite")) as saver:
            state = build(cfg, saver).invoke(state, {"configurable": {"thread_id": run_key}})
    else:
        state = _plain(cfg, state)
    wf = Workflow.load(cfg, state["run_id"])
    wf.ctx["graph"] = {"engine": used, "graph_run_id": run_key, "task": task, "path": state["path"], "status": state["status"]}
    wf._save()
    wf.audit.record("workflow_finished", **wf.ctx["graph"])
    return state
