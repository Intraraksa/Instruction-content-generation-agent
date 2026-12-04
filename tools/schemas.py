"""Data shapes shared by the workflow, the model backends and the checks.

The model output schemas carry no length or count constraints on purpose:
structured outputs do not enforce them, so tools/checks.py does it in code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict


class Strict(BaseModel):
    # Unknown keys are rejected, which also catches typos in human-edited JSON.
    model_config = ConfigDict(extra="forbid")


class SourceRef(Strict):
    chunk_id: str
    quote: str


class Objective(Strict):
    statement: str
    bloom_level: Literal["remember", "understand", "apply", "analyze"]
    sources: list[SourceRef]


class CoursePlan(Strict):
    title: str
    audience: str
    summary: str
    objectives: list[Objective]


class Section(Strict):
    heading: str
    body: str
    sources: list[SourceRef]


class Question(Strict):
    stem: str
    option_a: str
    option_b: str
    option_c: str
    option_d: str
    correct: Literal["A", "B", "C", "D"]
    rationale: str
    difficulty: Literal["easy", "medium", "hard"]
    source: SourceRef


class ModuleDraft(Strict):
    title: str
    sections: list[Section]
    key_takeaways: list[str]
    questions: list[Question]


class Finding(Strict):
    module_id: str
    location: str
    severity: Literal["blocker", "major", "minor"]
    category: Literal[
        "unsupported_claim", "contradiction", "compliance", "quiz_error", "clarity", "other"
    ]
    rule_id: str
    explanation: str
    suggested_fix: str


class ReviewReport(Strict):
    summary: str
    findings: list[Finding]


class Decision(Strict):
    """A human's answer at a review gate."""

    gate: Literal["objectives", "final"]
    action: Literal["approve", "edit", "revise", "reject"]
    reviewer: str
    feedback: str = ""
    module_ids: list[str] = []
    override_reason: str = ""
    minutes: float | None = None
    content: dict | None = None
    content_hash: str = ""


@dataclass
class LLMResult:
    data: dict
    meta: dict = field(default_factory=dict)


class LLMError(Exception):
    """A model call failed. The workflow stops; nothing is retried automatically."""

    def __init__(self, message: str, meta: dict | None = None):
        super().__init__(message)
        # Request details and token usage, when the call reached the model.
        self.meta = meta or {}


class LLMRefusal(LLMError):
    pass


class LLMTruncated(LLMError):
    pass


class LLMBadOutput(LLMError):
    pass


class LLMAPIError(LLMError):
    pass
