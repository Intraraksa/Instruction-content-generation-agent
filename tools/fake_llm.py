"""Offline stand-in for Claude, used for tests and free rehearsals.

It builds content out of real source sentences, so the checks run against
genuine quotes. Scenarios simulate the failures the workflow must survive.
"""

from __future__ import annotations

import re
import threading

from pydantic import BaseModel

from tools.checks import LIST_MARKER, MIN_QUOTE_CHARS
from tools.schemas import LLMAPIError, LLMRefusal, LLMResult, LLMTruncated

SCENARIOS = (
    "ok",
    "bad_quote_once",
    "bad_quote_always",
    "review_blocker_once",
    "refusal",
    "truncated",
    "fail_one_module",
)
INVENTED_QUOTE = "This sentence does not appear anywhere in the source documents."
DISTRACTORS = (
    "No rule in the documents covers this topic.",
    "The opposite of the documented rule applies.",
    "The matter is left entirely to personal preference.",
)


def sentences_of(text: str) -> list[str]:
    blocks: list[str] = [""]
    for line in text.split("\n"):
        if not line.strip() or LIST_MARKER.match(line):
            blocks.append("")
        blocks[-1] = f"{blocks[-1]} {LIST_MARKER.sub('', line).strip()}".strip()
    return [
        sentence.strip()
        for block in blocks
        for sentence in re.split(r"(?<=[.!?])\s+", block)
        if len(sentence.strip()) >= max(MIN_QUOTE_CHARS, 40)
    ]


class FakeBackend:
    name = "fake"
    model = "fake-offline"
    effort = "none"
    fallbacks = "off"

    def __init__(self, scenario: str = "ok"):
        if scenario not in SCENARIOS:
            raise ValueError(f"Unknown fake scenario {scenario!r}. Choose from: {', '.join(SCENARIOS)}")
        self.scenario = scenario
        self.calls: list[tuple[str, str]] = []  # (task, module id) of completed calls
        self._failed = False
        self._lock = threading.Lock()

    def check(self) -> str:
        return "Fake backend: no network and no cost."

    def generate(
        self,
        task: str,
        schema: type[BaseModel],
        system: str,
        source_block: str,
        instructions: str,
        payload: dict,
    ) -> LLMResult:
        module_id = payload.get("module_id", "")
        if self.scenario == "refusal":
            raise LLMRefusal("Simulated refusal.")
        if self.scenario == "truncated":
            raise LLMTruncated("Simulated truncated reply.")
        if self.scenario == "fail_one_module" and module_id == "M2":
            with self._lock:
                first, self._failed = not self._failed, True
            if first:
                raise LLMAPIError("Simulated API failure while writing M2.")
        data = schema.model_validate(getattr(self, f"_{task}")(payload)).model_dump()
        with self._lock:
            self.calls.append((task, module_id))
        usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        }
        meta = {
            "backend": self.name,
            "task": task,
            "requested_model": self.model,
            "served_model": self.model,
            "effort": self.effort,
            "request_id": None,
            "stop_reason": "end_turn",
            "usage": usage,
            "cost_usd": 0.0,
        }
        return LLMResult(data, meta)

    def _objectives(self, payload: dict) -> dict:
        candidates = []
        position = 0
        for document in payload["documents"]:
            for chunk in document["chunks"]:
                found = sentences_of(chunk["text"])
                if found:
                    candidates.append((position, chunk, found))
                position += 1
        richest = sorted(candidates, key=lambda item: -len(item[2]))[:4]
        objectives = [
            {
                "statement": f"Apply the rules on '{chunk['heading']}' when helping a customer.",
                "bloom_level": "apply",
                "sources": [{"chunk_id": chunk["chunk_id"], "quote": found[0]}],
            }
            for _, chunk, found in sorted(richest, key=lambda item: item[0])
        ]
        summary = "Offline test outline built from the source sentences."
        if payload.get("feedback"):
            summary += " Revised after reviewer feedback."
        return {
            "title": f"Training course: {payload['documents'][0]['filename']}",
            "audience": payload["audience"],
            "summary": summary,
            "objectives": objectives,
        }

    def _module(self, payload: dict) -> dict:
        chunk_id = payload["objective"]["sources"][0]["chunk_id"]
        chunk = next(
            c for d in payload["documents"] for c in d["chunks"] if c["chunk_id"] == chunk_id
        )
        found = sentences_of(chunk["text"])
        first, second = found[0], found[1 % len(found)]
        quote = first
        broken = self.scenario == "bad_quote_always" or (
            self.scenario == "bad_quote_once" and not payload["notes"]
        )
        if broken and payload["module_id"] == "M1":
            quote = INVENTED_QUOTE

        def question(stem: str, answer: str, letter: str) -> dict:
            wrong = iter(DISTRACTORS)
            options = {f"option_{x}": answer if x == letter.lower() else next(wrong) for x in "abcd"}
            return {
                "stem": stem,
                **options,
                "correct": letter,
                "rationale": "The source document states this directly.",
                "difficulty": "medium",
                "source": {"chunk_id": chunk_id, "quote": answer},
            }

        return {
            "title": chunk["heading"],
            "sections": [
                {
                    "heading": chunk["heading"],
                    "body": " ".join(found[:3]),
                    "sources": [{"chunk_id": chunk_id, "quote": quote}],
                }
            ],
            "key_takeaways": found[:2],
            "questions": [
                question(f"Which statement about '{chunk['heading']}' is correct?", first, "A"),
                question(f"What else does the policy say about '{chunk['heading']}'?", second, "B"),
            ],
        }

    def _review(self, payload: dict) -> dict:
        findings = []
        if self.scenario == "review_blocker_once" and payload["round"] == 0:
            findings.append(
                {
                    "module_id": "M1",
                    "location": "section 1",
                    "severity": "blocker",
                    "category": "unsupported_claim",
                    "rule_id": "",
                    "explanation": "Simulated reviewer finding.",
                    "suggested_fix": "Rewrite the section.",
                }
            )
        return {"summary": "Offline test review.", "findings": findings}
