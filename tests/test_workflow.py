"""The whole workflow with the offline backend."""

import csv
import os
import re
import subprocess
import sys
from collections import Counter

import pytest
from conftest import SAMPLE
from docx import Document

from agents.graph import open_graph, pending_gate, resume_run, snapshot, start_run, submit_decision
from agents.nodes import open_findings
from agents.state import MAX_AUTO_REVISIONS, MAX_HUMAN_REVISE_ROUNDS, ROOT
from tools import export
from tools.checks import summarize
from tools.fake_llm import FakeBackend
from tools.schemas import Decision, LLMAPIError, LLMRefusal

RUN = "test-run"


def begin(graph, path=SAMPLE, **extra):
    start_run(graph, RUN, [str(path)], "Customer service associates", **extra)


def decide(graph, gate, action="approve", **extra):
    current = pending_gate(graph, RUN)
    assert current and current["gate"] == gate, current
    extra.setdefault("content_hash", current["content_hash"])
    submit_decision(graph, RUN, Decision(gate=gate, action=action, reviewer="Tester", **extra))


def values(graph):
    return snapshot(graph, RUN).values


def module_calls(backend):
    return Counter(module for task, module in backend.calls if task == "module")


def to_final_gate(graph):
    begin(graph)
    decide(graph, "objectives")
    assert pending_gate(graph, RUN)["gate"] == "final"


def published_files(workspace):
    return workspace.output_dir / RUN


def test_publishes_only_after_both_approvals_across_restarts(workspace):
    backend = FakeBackend()
    with open_graph(backend, workspace) as graph:
        begin(graph)
        assert pending_gate(graph, RUN)["gate"] == "objectives"
        assert module_calls(backend) == {}
    with open_graph(backend, workspace) as graph:
        decide(graph, "objectives", minutes=5)
        assert not published_files(workspace).exists()
    with open_graph(backend, workspace) as graph:
        decide(graph, "final", minutes=15)
        assert values(graph)["status"] == "published"
        modules = values(graph)["modules"]
    folder = published_files(workspace)
    assert sorted(p.name for p in folder.iterdir()) == ["audit.jsonl", "course.docx", "quiz.csv", "review_report.docx"]
    with (folder / "quiz.csv").open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 2 * len(modules)
    assert list(rows[0]) == list(export.CSV_COLUMNS)
    text = "\n".join(p.text for p in Document(str(folder / "course.docx")).paragraphs)
    assert export.WATERMARK in text and "(correct)" not in text
    events = workspace.audit_log(RUN).read()
    assert [e["gate"] for e in events if e["event"] == "decision" and e["accepted"]] == ["objectives", "final"]
    assert events[-1]["event"] == "published"


@pytest.mark.parametrize("scenario", ["bad_quote_once", "review_blocker_once"])
def test_serious_finding_is_fixed_by_one_automatic_revision(workspace, scenario):
    backend = FakeBackend(scenario)
    with open_graph(backend, workspace) as graph:
        to_final_gate(graph)
        assert values(graph)["auto_revisions"] == 1
        assert summarize(open_findings(values(graph)))["blocker"] == 0
    calls = module_calls(backend)
    assert calls["M1"] == 2 and all(count == 1 for name, count in calls.items() if name != "M1")


def test_automatic_revisions_are_bounded_and_blockers_need_an_override(workspace):
    backend = FakeBackend("bad_quote_always")
    with open_graph(backend, workspace) as graph:
        to_final_gate(graph)
        assert values(graph)["auto_revisions"] == MAX_AUTO_REVISIONS
        assert module_calls(backend)["M1"] == 1 + MAX_AUTO_REVISIONS
        assert pending_gate(graph, RUN)["findings"]["blocker"] >= 1
        decide(graph, "final")
        assert pending_gate(graph, RUN)["gate"] == "final"
        assert not published_files(workspace).exists()
        decide(graph, "final", override_reason="Accepted for the test")
        assert values(graph)["status"] == "published"


def test_stale_approval_is_not_accepted(workspace):
    with open_graph(FakeBackend(), workspace) as graph:
        begin(graph)
        decide(graph, "objectives", content_hash="0" * 64)
        assert pending_gate(graph, RUN)["gate"] == "objectives"
        assert values(graph)["next_step"] == "retry"


@pytest.mark.parametrize("gate", ["objectives", "final"])
def test_rejection_publishes_nothing(workspace, gate):
    with open_graph(FakeBackend(), workspace) as graph:
        begin(graph)
        if gate == "final":
            decide(graph, "objectives")
        decide(graph, gate, "reject", feedback="Not suitable")
        assert values(graph)["status"] == "rejected"
        assert pending_gate(graph, RUN) is None
    assert not published_files(workspace).exists()


def test_designer_revision_rounds_are_limited(workspace):
    backend = FakeBackend()
    with open_graph(backend, workspace) as graph:
        begin(graph)
        for _ in range(MAX_HUMAN_REVISE_ROUNDS):
            decide(graph, "objectives", "revise", feedback="Sharper verbs")
        assert pending_gate(graph, RUN)["rounds_left"] == 0
        decide(graph, "objectives", "revise", feedback="Once more")
        assert values(graph)["next_step"] == "retry"
    assert sum(task == "objectives" for task, _ in backend.calls) == 1 + MAX_HUMAN_REVISE_ROUNDS


def test_designer_revision_rewrites_only_the_named_module(workspace):
    backend = FakeBackend()
    with open_graph(backend, workspace) as graph:
        to_final_gate(graph)
        decide(graph, "final", "revise", feedback="Add an example", module_ids=["M2"])
        assert pending_gate(graph, RUN)["gate"] == "final"
        assert values(graph)["auto_revisions"] == 0
    calls = module_calls(backend)
    assert calls["M2"] == 2 and calls["M1"] == calls["M3"] == 1


def test_designer_edit_is_rechecked_and_never_rewritten(workspace):
    backend = FakeBackend()
    with open_graph(backend, workspace) as graph:
        to_final_gate(graph)
        edited = dict(values(graph)["modules"])
        edited["M1"]["sections"][0]["body"] = "The designer wrote that there are 99 options."
        written = module_calls(backend)
        decide(graph, "final", "edit", content=edited)
        state = values(graph)
        assert pending_gate(graph, RUN)["gate"] == "final"
        assert state["modules"]["M1"]["sections"][0]["body"].startswith("The designer wrote")
        assert any("99" in f["explanation"] for f in state["check_findings"])
        assert module_calls(backend) == written
        assert sum(task == "review" for task, _ in backend.calls) == 2


def test_revising_another_module_leaves_designer_edits_alone(workspace):
    backend = FakeBackend()
    with open_graph(backend, workspace) as graph:
        to_final_gate(graph)
        edited = dict(values(graph)["modules"])
        edited["M1"]["sections"][0]["body"] = "The designer wrote that there are 99 options."
        decide(graph, "final", "edit", content=edited)
        decide(graph, "final", "revise", feedback="Add an example", module_ids=["M2"])
        state = values(graph)
        assert state["modules"]["M1"]["sections"][0]["body"].startswith("The designer wrote")
        assert state["auto_revisions"] == 0
    assert module_calls(backend)["M1"] == 1 and module_calls(backend)["M2"] == 2


def test_edited_objectives_drive_the_modules(workspace):
    with open_graph(FakeBackend(), workspace) as graph:
        begin(graph)
        edited = export.objectives_editable(values(graph)["plan"])
        edited["objectives"] = edited["objectives"][1:]
        decide(graph, "objectives", "edit", content=edited)
        assert [o["id"] for o in values(graph)["plan"]["objectives"]] == ["O1", "O2", "O3"]
        decide(graph, "objectives")
        assert sorted(values(graph)["modules"]) == ["M1", "M2", "M3"]


def test_publish_refuses_content_changed_after_approval(workspace):
    with pytest.raises(export.PublishError, match="changed"):
        export.publish(
            workspace.output_dir, RUN, {"objectives": []}, {}, [], [], [], [],
            {"final": {"content_hash": "something else"}}, workspace.audit_log(RUN), {}, True,
        )
    assert not workspace.output_dir.exists()


def test_resume_after_a_failed_module_repeats_no_finished_call(workspace):
    backend = FakeBackend("fail_one_module")
    with open_graph(backend, workspace) as graph:
        begin(graph)
        with pytest.raises(LLMAPIError):
            decide(graph, "objectives")
    with open_graph(backend, workspace) as graph:
        assert pending_gate(graph, RUN) is None and snapshot(graph, RUN).next
        resume_run(graph, RUN)
        assert pending_gate(graph, RUN)["gate"] == "final"
        written = sorted(values(graph)["modules"])
    assert module_calls(backend) == Counter(written)


def test_refusal_stops_the_run_and_is_audited(workspace):
    with open_graph(FakeBackend("refusal"), workspace) as graph:
        with pytest.raises(LLMRefusal):
            begin(graph)
        assert snapshot(graph, RUN).next == ("extract_objectives",)
    assert workspace.audit_log(RUN).read()[-1]["error"] == "LLMRefusal"


def test_sensitive_data_blocks_before_any_model_call(workspace, tmp_path):
    path = tmp_path / "pii.md"
    path.write_text("# Notes\nThe customer SSN is 123-45-6789 and must be protected at all times.", encoding="utf-8")
    backend = FakeBackend()
    with open_graph(backend, workspace) as graph:
        begin(graph, path)
        assert values(graph)["status"] == "blocked"
        assert backend.calls == []
        start_run(graph, "override-run", [str(path)], "Staff", "Synthetic number used for training")
        assert pending_gate(graph, "override-run")["gate"] == "objectives"


def test_command_line_across_processes(tmp_path):
    environment = {
        **os.environ,
        "LCG_HOME": str(tmp_path),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "LANGGRAPH_STRICT_MSGPACK": "true",
    }

    def cli(*arguments, expect=0):
        done = subprocess.run(
            [sys.executable, "-m", "agents.cli", *arguments],
            cwd=ROOT, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        assert done.returncode == expect, done.stdout + done.stderr
        return done.stdout + done.stderr

    started = cli("run", str(SAMPLE), "--audience", "Associates", "--fake")
    run_id = re.search(r"Run (\S+) started", started).group(1)
    gate1 = (run_id, "--gate", "objectives", "--reviewer", "Tester")
    gate2 = (run_id, "--gate", "final", "--reviewer", "Tester")

    review = tmp_path / ".tmp" / "runs" / run_id / "review" / "objectives.json"
    review.write_text(review.read_text(encoding="utf-8").replace("Offline test outline", "Edited outline"), encoding="utf-8")
    assert "not submitted" in cli("approve", *gate1, expect=2)
    assert "not submitted" in cli("revise", *gate1, "--feedback", "Shorter", expect=2)
    cli("edit", *gate1)
    cli("approve", *gate1, "--minutes", "5")
    assert "not 'objectives'" in cli("approve", *gate1, expect=2)
    assert not (tmp_path / "output" / run_id).exists()
    assert "Status:  published" in cli("approve", *gate2, "--minutes", "10")
    assert (tmp_path / "output" / run_id / "course.docx").is_file()
    assert "published" in cli("status")
