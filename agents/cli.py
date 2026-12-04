"""Command line for instructional designers.

    python -m agents.cli run <files> --audience "..." [--fake]
    python -m agents.cli status [run_id]
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from pydantic import ValidationError

from agents.graph import open_graph, pending_gate, resume_run, snapshot, start_run, submit_decision
from agents.nodes import expected_module_ids, open_findings, validate_modules
from agents.state import ROOT, Workspace
from tools import checks, export
from tools.audit import now, usage_totals
from tools.claude_llm import ClaudeBackend
from tools.documents import DocumentError, load_documents
from tools.fake_llm import FakeBackend
from tools.schemas import CoursePlan, Decision, LLMError

PROGRAM = "python -m agents.cli"
GATES = ("objectives", "final")


class CliError(Exception):
    pass


def make_backend(meta: dict):
    """A run keeps the backend it started with, so a rehearsal can never turn into a paid call."""
    if meta["backend"] == "fake":
        return FakeBackend(meta.get("scenario") or "ok")
    return ClaudeBackend(model=meta["model"], effort=meta["effort"], fallbacks=meta["fallbacks"])


def load_meta(workspace: Workspace, run_id: str) -> dict:
    path = workspace.run_dir(run_id) / "run.json"
    if not path.is_file():
        raise CliError(f"Unknown run id: {run_id}. List runs with `{PROGRAM} status`.")
    return json.loads(path.read_text(encoding="utf-8"))


def current_content(values: dict, gate: str) -> dict:
    return export.objectives_editable(values["plan"]) if gate == "objectives" else dict(values["modules"])


def review_file(workspace: Workspace, run_id: str, gate: str) -> Path:
    name = export.OBJECTIVES_FILE if gate == "objectives" else export.MODULES_FILE
    return workspace.review_dir(run_id) / name


def read_edited(path: Path, gate: str, plan: dict) -> dict:
    if not path.is_file():
        raise CliError(f"Review file is missing: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if gate == "final":
            return validate_modules(raw, plan)
        edited = CoursePlan.model_validate(raw).model_dump()
        if not edited["objectives"]:
            raise ValueError("At least one objective is required.")
        return edited
    except (ValidationError, ValueError) as exc:  # includes bad JSON
        raise CliError(f"{path.name} is not valid:\n{exc}") from exc


def findings_at(values: dict, gate: str) -> list[dict]:
    return values["plan_findings"] if gate == "objectives" else open_findings(values)


def describe(item: dict) -> str:
    return f"  [{item['severity']}] {item['module_id']} {item['location']}: {item['explanation']}"


def print_status(graph, workspace: Workspace, run_id: str) -> None:
    meta = load_meta(workspace, run_id)
    state = snapshot(graph, run_id)
    values = state.values
    print(f"\nRun:     {run_id}")
    print(f"Backend: {meta['backend']} ({meta['model']})")
    if not values:
        print("Status:  nothing saved yet")
        return
    events = workspace.audit_log(run_id).read()
    gate = pending_gate(graph, run_id)
    if gate:
        name = gate["gate"]
        findings = findings_at(values, name)
        counts = checks.summarize(findings)
        decisions = [e for e in events if e["event"] == "decision"]
        if values.get("next_step") == "retry" and decisions and not decisions[-1]["accepted"]:
            print(f"Last decision was not accepted: {decisions[-1]['problem']}")
        print(f"Status:  waiting for you at gate '{name}'")
        print(
            f"Findings: {counts['blocker']} blocker, {counts['major']} major, {counts['minor']} minor. "
            f"Revision rounds left: {gate['rounds_left']}"
        )
        for item in checks.serious(findings)[:15]:
            print(describe(item))
        if name == "objectives":
            for flag in values["flags"][:15]:
                print(f"  [screening: {flag['level']}] {flag['kind']}: {flag['detail']}")
            print("Objectives:")
            for objective in values["plan"]["objectives"]:
                print(f"  {objective['id']}. {objective['statement']}")
        else:
            print("Modules:")
            for module_id, module in export.ordered(values["modules"]):
                print(f"  {module_id}. {module['title']}")
        readable = "objectives.md" if name == "objectives" else "preview.md"
        print(f"Read:    {Path(gate['review_dir']) / readable}")
        print(f"Edit:    {review_file(workspace, run_id, name)}")
        tail = f"{run_id} --gate {name} --reviewer \"Your Name\""
        print("Next:")
        print(f"  {PROGRAM} approve {tail}")
        print(f"  {PROGRAM} edit {tail}            (after changing the JSON file)")
        target = " --module M1" if name == "final" else ""
        print(f"  {PROGRAM} revise {tail} --feedback \"...\"{target}")
        print(f"  {PROGRAM} reject {tail} --reason \"...\"")
    elif values.get("status") == "published":
        print("Status:  published")
        for path in values["outputs"].values():
            print(f"  {path}")
    elif values.get("status") == "blocked" and not state.next:
        print("Status:  blocked before any model call. Sensitive data was found:")
        for flag in values["flags"]:
            if flag["level"] == "block":
                print(f"  {flag['chunk_id']}: {flag['detail']}")
        print("Remove the data and start a new run. If it is a false alarm, use --allow-sensitive \"reason\".")
    elif values.get("status") == "rejected" and not state.next:
        print("Status:  rejected. Nothing was published.")
    elif state.next:
        print(f"Status:  stopped before step: {', '.join(sorted(set(state.next)))}")
        errors = [e for e in events if e["event"] == "llm_error"]
        if errors:
            print(f"Last model error: {errors[-1]['message']}")
        print(f"Continue with: {PROGRAM} resume {run_id}")
    totals = usage_totals(events)
    print(
        f"Usage:   {totals['calls']} model calls, {totals['input_tokens']:,} input, "
        f"{totals['cache_read_input_tokens']:,} cache read, {totals['output_tokens']:,} output tokens, "
        f"about ${totals['cost_usd']:.2f}"
    )


def execute(graph, workspace: Workspace, run_id: str, action) -> int:
    try:
        action()
    except LLMError as exc:
        print(f"\nStopped: {type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"Nothing was retried. When ready: {PROGRAM} resume {run_id}", file=sys.stderr)
        return 1
    print_status(graph, workspace, run_id)
    return 0


def command_check(args, workspace: Workspace) -> int:
    try:
        print(ClaudeBackend().check())
    except LLMError as exc:
        print(f"Check failed: {exc}", file=sys.stderr)
        return 1
    return 0


def command_run(args, workspace: Workspace) -> int:
    files = [str(Path(name).resolve()) for name in args.files]
    load_documents(files)  # fail before creating a run if a file cannot be read
    if args.fake:
        backend = FakeBackend(os.getenv("LCG_FAKE_SCENARIO") or "ok")
    else:
        backend = ClaudeBackend()
    run_id = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
    meta = {
        "run_id": run_id,
        "created": now(),
        "backend": backend.name,
        "model": backend.model,
        "effort": backend.effort,
        "fallbacks": backend.fallbacks,
        "scenario": getattr(backend, "scenario", ""),
        "audience": args.audience,
        "files": files,
    }
    run_dir = workspace.run_dir(run_id)
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"Run {run_id} started with the {backend.name} backend.", flush=True)
    with open_graph(backend, workspace) as graph:
        return execute(
            graph, workspace, run_id,
            lambda: start_run(graph, run_id, files, args.audience, args.allow_sensitive or ""),
        )


def command_status(args, workspace: Workspace) -> int:
    if args.run_id:
        meta = load_meta(workspace, args.run_id)
        with open_graph(make_backend(meta), workspace) as graph:
            print_status(graph, workspace, args.run_id)
        return 0
    runs = sorted(p.parent.name for p in workspace.runs_dir.glob("*/run.json"))
    if not runs:
        print("No runs yet.")
        return 0
    with open_graph(FakeBackend(), workspace) as graph:  # reading state calls no model
        for run_id in runs:
            meta = load_meta(workspace, run_id)
            gate = pending_gate(graph, run_id)
            values = snapshot(graph, run_id).values
            where = f"waiting at gate '{gate['gate']}'" if gate else values.get("status", "not started")
            print(f"{run_id}  {meta['backend']:6}  {where}")
    return 0


def command_gate(args, workspace: Workspace) -> int:
    meta = load_meta(workspace, args.run_id)
    with open_graph(make_backend(meta), workspace) as graph:
        gate = pending_gate(graph, args.run_id)
        if gate is None:
            raise CliError(f"This run is not waiting at a gate. See `{PROGRAM} status {args.run_id}`.")
        if gate["gate"] != args.gate:
            raise CliError(f"The run is at gate '{gate['gate']}', not '{args.gate}'.")
        if not args.reviewer.strip():
            raise CliError("--reviewer cannot be empty.")
        values = snapshot(graph, args.run_id).values
        decision = Decision(
            gate=args.gate, action=args.command, reviewer=args.reviewer.strip(),
            minutes=args.minutes, content_hash=gate["content_hash"],
        )
        path = review_file(workspace, args.run_id, args.gate)
        if args.command in ("approve", "revise") and path.is_file():
            # Approving would ignore unsubmitted changes, and revising would overwrite them.
            if read_edited(path, args.gate, values["plan"]) != current_content(values, args.gate):
                raise CliError(f"{path.name} has changes you have not submitted. Run `edit` first, or undo them.")
        if args.command == "approve":
            blockers = [f for f in findings_at(values, args.gate) if f["severity"] == "blocker"]
            if blockers and not (args.override or "").strip():
                listing = "\n".join(describe(f) for f in blockers)
                raise CliError(f"Blocker findings remain:\n{listing}\nFix them, or approve with --override \"reason\".")
            decision.override_reason = (args.override or "").strip()
        elif args.command == "edit":
            edited = read_edited(path, args.gate, values["plan"])
            if edited == current_content(values, args.gate):
                raise CliError(f"No changes found in {path}.")
            decision.content = edited
        elif args.command == "revise":
            if gate["rounds_left"] <= 0:
                raise CliError("No revision rounds are left. Edit the file, approve, or reject.")
            if not args.feedback.strip():
                raise CliError("--feedback cannot be empty.")
            decision.feedback = args.feedback.strip()
            if args.gate == "final":
                known = expected_module_ids(values["plan"])
                chosen = known if args.all else [m.upper() for m in args.module or []]
                if not chosen or set(chosen) - set(known):
                    raise CliError(f"Choose --all or --module from: {', '.join(known)}")
                decision.module_ids = chosen
        else:
            decision.feedback = args.reason.strip()
        return execute(graph, workspace, args.run_id, lambda: submit_decision(graph, args.run_id, decision))


def command_resume(args, workspace: Workspace) -> int:
    meta = load_meta(workspace, args.run_id)
    with open_graph(make_backend(meta), workspace) as graph:
        if pending_gate(graph, args.run_id):
            raise CliError("This run is waiting for a review decision, not for a resume.")
        if not snapshot(graph, args.run_id).next:
            raise CliError("There is nothing to resume.")
        return execute(graph, workspace, args.run_id, lambda: resume_run(graph, args.run_id))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROGRAM, description="Draft training from business documents.")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("check", help="confirm Claude credentials (no cost)").set_defaults(handler=command_check)

    run = commands.add_parser("run", help="start a new course from documents")
    run.add_argument("files", nargs="+")
    run.add_argument("--audience", required=True)
    run.add_argument("--fake", action="store_true", help="offline rehearsal: no API calls, no cost")
    run.add_argument("--allow-sensitive", metavar="REASON", help="continue despite a sensitive-data match")
    run.set_defaults(handler=command_run)

    status = commands.add_parser("status", help="show runs, or one run in detail")
    status.add_argument("run_id", nargs="?")
    status.set_defaults(handler=command_status)

    gate = argparse.ArgumentParser(add_help=False)
    gate.add_argument("run_id")
    gate.add_argument("--gate", required=True, choices=GATES)
    gate.add_argument("--reviewer", required=True)
    gate.add_argument("--minutes", type=float, help="your active review time, for measuring the saving")

    approve = commands.add_parser("approve", parents=[gate], help="approve the current content")
    approve.add_argument("--override", metavar="REASON", help="approve despite blocker findings")
    commands.add_parser("edit", parents=[gate], help="submit your changes to the review JSON")
    revise = commands.add_parser("revise", parents=[gate], help="ask the model for changes")
    revise.add_argument("--feedback", required=True)
    revise.add_argument("--module", action="append", help="final gate: module to revise (repeatable)")
    revise.add_argument("--all", action="store_true", help="final gate: revise every module")
    reject = commands.add_parser("reject", parents=[gate], help="end the run without publishing")
    reject.add_argument("--reason", required=True)
    for name in ("approve", "edit", "revise", "reject"):
        commands.choices[name].set_defaults(handler=command_gate)

    resume = commands.add_parser("resume", help="continue a run after a failure")
    resume.add_argument("run_id")
    resume.set_defaults(handler=command_resume)
    return parser


def main(argv: list[str] | None = None) -> int:
    load_dotenv(ROOT / ".env")
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args, Workspace.default())
    except (CliError, DocumentError, export.PublishError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
