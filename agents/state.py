"""Graph state, limits and file locations.

State holds only plain dicts, lists, strings and numbers so that checkpoints
stay portable and safe to load.
"""

from __future__ import annotations

import operator
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, TypedDict

from tools.audit import AuditLog

ROOT = Path(__file__).resolve().parents[1]

MAX_AUTO_REVISIONS = 2
MAX_HUMAN_REVISE_ROUNDS = 3
MAX_CONCURRENCY = 4
RECURSION_LIMIT = 60


def merge_modules(current: dict, update: dict) -> dict:
    """Parallel module writers add to the dict; a full set marked __replace__ overwrites it."""
    if update.get("__replace__"):
        return {key: value for key, value in update.items() if key != "__replace__"}
    return {**(current or {}), **update}


class CourseState(TypedDict, total=False):
    run_id: str
    audience: str
    source_paths: list[str]
    allow_sensitive_reason: str
    documents: list[dict]
    flags: list[dict]
    blocked: bool

    plan: dict
    plan_findings: list[dict]
    objectives_feedback: str

    modules: Annotated[dict, merge_modules]
    work_queue: list[str]
    job_notes: dict
    check_findings: list[dict]
    review_findings: list[dict]
    history: Annotated[list, operator.add]

    auto_revisions: int
    allow_auto_revision: bool
    designer_edited: list[str]  # modules that automatic revision must leave alone
    revision_request: dict
    human_rounds: dict

    content_hash: str
    decision: dict
    next_step: str
    approvals: dict
    status: str
    outputs: dict


class ModuleJob(TypedDict):
    """What one parallel module writer receives."""

    run_id: str
    audience: str
    documents: list[dict]
    plan: dict
    module_id: str
    notes: list[str]
    previous: dict | None


@dataclass(frozen=True)
class Workspace:
    state_dir: Path
    audit_dir: Path
    output_dir: Path
    rules_path: Path

    @classmethod
    def default(cls, home: Path | str | None = None) -> "Workspace":
        home = Path(home or os.getenv("LCG_HOME") or ROOT)
        return cls(
            state_dir=Path(os.getenv("LCG_STATE_DIR") or home / ".tmp"),
            audit_dir=home / "audit",
            output_dir=home / "output",
            rules_path=ROOT / "workflows" / "compliance_rules.json",
        )

    @property
    def db_path(self) -> Path:
        return self.state_dir / "checkpoints.sqlite"

    @property
    def runs_dir(self) -> Path:
        return self.state_dir / "runs"

    def run_dir(self, run_id: str) -> Path:
        return self.runs_dir / run_id

    def review_dir(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "review"

    def audit_log(self, run_id: str) -> AuditLog:
        return AuditLog(self.audit_dir / f"{run_id}.jsonl")
