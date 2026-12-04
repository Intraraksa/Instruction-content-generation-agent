"""Wire the workflow and offer the few operations the CLI and tests need."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from agents.nodes import Nodes
from agents.state import MAX_CONCURRENCY, RECURSION_LIMIT, CourseState, Workspace
from tools.checks import load_rules
from tools.schemas import Decision


def build_graph(backend, workspace: Workspace, checkpointer):
    nodes = Nodes(backend, workspace, load_rules(workspace.rules_path))
    graph = StateGraph(CourseState)
    for name, function in (
        ("ingest", nodes.ingest),
        ("screen", nodes.screen),
        ("extract_objectives", nodes.extract_objectives),
        ("check_objectives", nodes.check_objectives),
        ("gate_objectives", nodes.gate_objectives),
        ("apply_objectives", nodes.apply_objectives),
        ("lead_module", nodes.write_module),
        ("module", nodes.write_module),
        ("check_modules", nodes.check_modules),
        ("compliance_review", nodes.compliance_review),
        ("plan_revision", nodes.plan_revision),
        ("prepare_final", nodes.prepare_final),
        ("gate_final", nodes.gate_final),
        ("apply_final", nodes.apply_final),
        ("publish", nodes.publish),
        ("close", nodes.close),
    ):
        graph.add_node(name, function)

    graph.add_edge(START, "ingest")
    graph.add_edge("ingest", "screen")
    graph.add_conditional_edges("screen", nodes.route_screen, ["close", "extract_objectives"])
    graph.add_edge("extract_objectives", "check_objectives")
    graph.add_edge("check_objectives", "gate_objectives")
    graph.add_edge("gate_objectives", "apply_objectives")
    graph.add_conditional_edges(
        "apply_objectives",
        nodes.route_objectives,
        ["lead_module", "extract_objectives", "check_objectives", "gate_objectives", "close"],
    )
    graph.add_conditional_edges("lead_module", nodes.route_after_lead, ["module", "check_modules"])
    graph.add_edge("module", "check_modules")
    graph.add_edge("check_modules", "compliance_review")
    graph.add_conditional_edges("compliance_review", nodes.triage, ["plan_revision", "prepare_final"])
    graph.add_conditional_edges("plan_revision", nodes.route_revision, ["lead_module"])
    graph.add_edge("prepare_final", "gate_final")
    graph.add_edge("gate_final", "apply_final")
    graph.add_conditional_edges(
        "apply_final",
        nodes.route_final,
        ["publish", "plan_revision", "check_modules", "close", "gate_final"],
    )
    graph.add_edge("publish", END)
    graph.add_edge("close", END)
    return graph.compile(checkpointer=checkpointer)


@contextmanager
def open_graph(backend, workspace: Workspace):
    workspace.state_dir.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(workspace.db_path, check_same_thread=False)
    try:
        yield build_graph(backend, workspace, SqliteSaver(connection))
    finally:
        connection.close()


def run_config(run_id: str) -> dict:
    return {
        "configurable": {"thread_id": run_id},
        "max_concurrency": MAX_CONCURRENCY,
        "recursion_limit": RECURSION_LIMIT,
    }


def start_run(graph, run_id: str, source_paths: list[str], audience: str, allow_sensitive_reason: str = ""):
    initial = {
        "run_id": run_id,
        "source_paths": source_paths,
        "audience": audience,
        "allow_sensitive_reason": allow_sensitive_reason,
    }
    return graph.invoke(initial, run_config(run_id))


def submit_decision(graph, run_id: str, decision: Decision):
    return graph.invoke(Command(resume=decision.model_dump()), run_config(run_id))


def resume_run(graph, run_id: str):
    """Continue after a failure. Parallel work that finished is not repeated."""
    return graph.invoke(None, run_config(run_id))


def snapshot(graph, run_id: str):
    return graph.get_state(run_config(run_id))


def pending_gate(graph, run_id: str) -> dict | None:
    for task in snapshot(graph, run_id).tasks:
        for pending in task.interrupts:
            return pending.value
    return None
