"""Deterministic verification of model output against the source documents."""

from __future__ import annotations

import copy
import json
import re
import unicodedata
from pathlib import Path

from tools.documents import EMAIL, PHONE

MIN_QUOTE_CHARS = 20
MIN_OBJECTIVES = 3
MAX_OBJECTIVES = 6
MIN_QUESTIONS = 2
SERIOUS = ("blocker", "major")

LIST_MARKER = re.compile(r"(?m)^\s*(?:[-*•]|\d{1,2}[.)])\s+")
NUMBER = re.compile(r"(?<![A-Za-z0-9_.])\d+(?:,\d{3})*(?:\.\d+)?")
LABELLED_NUMBER = re.compile(
    r"\b(?:step|module|section|objective|question|option|part)\s+\d+", re.IGNORECASE
)
NUMBER_WORDS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12",
    "fourteen": "14", "fifteen": "15", "twenty": "20", "thirty": "30", "sixty": "60",
    "ninety": "90",
}
URL = re.compile(r"\bhttps?://[^\s)\]>\"']+|\bwww\.[^\s)\]>\"']+", re.IGNORECASE)
NEGATION_BEFORE = re.compile(r"\b(?:never|not|cannot|avoid)\b|n't\b", re.IGNORECASE)
PROHIBITION = re.compile(r"\b(?:prohibited|forbidden)\b", re.IGNORECASE)


def finding(
    module_id: str,
    location: str,
    severity: str,
    category: str,
    explanation: str,
    suggested_fix: str = "",
    rule_id: str = "",
    origin: str = "check",
) -> dict:
    return {
        "module_id": module_id,
        "location": location,
        "severity": severity,
        "category": category,
        "rule_id": rule_id,
        "explanation": explanation,
        "suggested_fix": suggested_fix,
        "origin": origin,
    }


def summarize(findings: list[dict]) -> dict:
    counts = {"blocker": 0, "major": 0, "minor": 0}
    for item in findings:
        counts[item["severity"]] += 1
    return counts


def serious(findings: list[dict]) -> list[dict]:
    return [item for item in findings if item["severity"] in SERIOUS]


def normalize(text: str) -> str:
    """Forgive formatting differences only. Words must match exactly."""
    text = unicodedata.normalize("NFKC", text)
    text = LIST_MARKER.sub("", text)
    text = text.translate(str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'}))
    text = re.sub("[‐-―−]", "-", text)
    return " ".join(text.split()).casefold()


class SourceIndex:
    def __init__(self, documents: list[dict]):
        self.chunks: dict[str, str] = {}
        self.info: dict[str, dict] = {}
        raw: list[str] = []
        for document in documents:
            for chunk in document["chunks"]:
                text = f"{chunk['heading']}\n{chunk['text']}"
                raw.append(text)
                self.chunks[chunk["chunk_id"]] = normalize(text)
                self.info[chunk["chunk_id"]] = {
                    "filename": document["filename"],
                    "heading": chunk["heading"],
                }
        self.text = "\n".join(raw)
        self.lowered = self.text.casefold()
        self.numbers = numbers_in(self.text)
        words = re.findall(r"[a-z]+", self.lowered)
        self.numbers |= {NUMBER_WORDS[word] for word in words if word in NUMBER_WORDS}

    def locate(self, quote: str, claimed: str) -> str | None:
        wanted = normalize(quote).strip(' ."\'')
        if not wanted:
            return None
        if wanted in self.chunks.get(claimed, ""):
            return claimed
        return next((cid for cid, text in self.chunks.items() if wanted in text), None)

    def describe(self, chunk_id: str) -> tuple[str, str]:
        info = self.info.get(chunk_id)
        return (info["filename"], info["heading"]) if info else ("unknown", chunk_id)


def numbers_in(text: str) -> set[str]:
    text = LABELLED_NUMBER.sub(" ", LIST_MARKER.sub(" ", text))
    found = set()
    for value in NUMBER.findall(text):
        value = value.replace(",", "")
        if "." in value:
            value = value.rstrip("0").rstrip(".")
        found.add(value.lstrip("0") or "0")
    return found


def _check_reference(ref: dict, index: SourceIndex, module_id: str, location: str, out: list[dict]) -> None:
    if len(normalize(ref["quote"])) < MIN_QUOTE_CHARS:
        out.append(
            finding(module_id, location, "major", "unsupported_claim",
                    f"Source quote is too short to verify: {ref['quote']!r}",
                    f"Quote at least {MIN_QUOTE_CHARS} characters from the source.")
        )
        return
    found = index.locate(ref["quote"], ref["chunk_id"])
    if found is None:
        out.append(
            finding(module_id, location, "blocker", "unsupported_claim",
                    f"Quote not found in the source documents: {ref['quote'][:160]!r}",
                    "Copy the quote exactly from the source, or remove the claim.")
        )
    elif found != ref["chunk_id"]:
        out.append(
            finding(module_id, location, "minor", "other",
                    f"Source reference repaired from {ref['chunk_id']} to {found}.")
        )
        ref["chunk_id"] = found


def check_plan(plan: dict, documents: list[dict]) -> tuple[dict, list[dict]]:
    plan = copy.deepcopy(plan)
    index = SourceIndex(documents)
    out: list[dict] = []
    objectives = plan["objectives"]
    if not MIN_OBJECTIVES <= len(objectives) <= MAX_OBJECTIVES:
        out.append(
            finding("PLAN", "objectives", "major", "other",
                    f"{len(objectives)} objectives; expected {MIN_OBJECTIVES} to {MAX_OBJECTIVES}.")
        )
    seen: set[str] = set()
    for objective in objectives:
        location = objective["id"]
        statement = normalize(objective["statement"])
        if not statement:
            out.append(finding("PLAN", location, "major", "clarity", "Objective statement is empty."))
        elif statement in seen:
            out.append(finding("PLAN", location, "major", "clarity", "Duplicate objective."))
        seen.add(statement)
        if not objective["sources"]:
            out.append(finding("PLAN", location, "blocker", "unsupported_claim", "Objective has no source."))
        for ref in objective["sources"]:
            _check_reference(ref, index, "PLAN", location, out)
    return plan, out


def _check_banned(text: str, rules: dict, module_id: str, location: str, out: list[dict]) -> None:
    for sentence in re.split(r"(?<=[.!?])\s+|\n", text):
        for rule in rules["banned_patterns"]:
            match = re.search(rule["pattern"], sentence, re.IGNORECASE)
            if not match:
                continue
            quoted_as_forbidden = NEGATION_BEFORE.search(sentence[: match.start()]) or PROHIBITION.search(sentence)
            severity = "minor" if quoted_as_forbidden else rule["severity"]
            note = " (appears inside a prohibition; confirm the wording)" if quoted_as_forbidden else ""
            out.append(
                finding(module_id, location, severity, "compliance",
                        f"Banned phrase {match.group()!r}: {rule['reason']}{note}",
                        "Reword the sentence.", rule["id"])
            )


def _check_links(text: str, index: SourceIndex, module_id: str, location: str, out: list[dict]) -> None:
    for pattern in (URL, EMAIL, PHONE):
        for match in pattern.finditer(text):
            value = match.group().rstrip(".,;:")
            if value.casefold() not in index.lowered:
                out.append(
                    finding(module_id, location, "blocker", "unsupported_claim",
                            f"Link or contact not present in the source: {value!r}", "Remove it.")
                )


def _check_numbers(text: str, index: SourceIndex, module_id: str, location: str, out: list[dict]) -> None:
    unknown = sorted(numbers_in(text) - index.numbers)
    if unknown:
        out.append(
            finding(module_id, location, "major", "unsupported_claim",
                    f"Number(s) not found in the source: {', '.join(unknown)}",
                    "Use only figures stated in the source.")
        )


def module_id_for(objective_id: str) -> str:
    return "M" + objective_id.lstrip("O")


def check_modules(
    modules: dict, plan: dict, documents: list[dict], rules: dict
) -> tuple[dict, list[dict]]:
    modules = copy.deepcopy(modules)
    index = SourceIndex(documents)
    out: list[dict] = []
    expected = {module_id_for(o["id"]): o for o in plan["objectives"]}
    for module_id, objective in expected.items():
        if module_id not in modules:
            out.append(
                finding(module_id, "module", "major", "other",
                        f"Objective {objective['id']} has no module.", "Write the module.")
            )
    for module_id, module in modules.items():
        if module_id not in expected:
            out.append(finding(module_id, "module", "major", "other", "Module matches no objective."))
        if not module["sections"]:
            out.append(finding(module_id, "sections", "major", "other", "Module has no lesson sections."))
        for number, section in enumerate(module["sections"], start=1):
            location = f"section {number}"
            if not section["body"].strip():
                out.append(finding(module_id, location, "major", "clarity", "Section is empty."))
            if not section["sources"]:
                out.append(finding(module_id, location, "blocker", "unsupported_claim", "Section has no source."))
            for ref in section["sources"]:
                _check_reference(ref, index, module_id, location, out)
            text = f"{section['heading']}\n{section['body']}"
            _check_numbers(section["body"], index, module_id, location, out)
            _check_links(text, index, module_id, location, out)
            _check_banned(text, rules, module_id, location, out)
        if not module["key_takeaways"]:
            out.append(finding(module_id, "takeaways", "minor", "clarity", "No key takeaways."))
        for takeaway in module["key_takeaways"]:
            _check_numbers(takeaway, index, module_id, "takeaways", out)
            _check_links(takeaway, index, module_id, "takeaways", out)
            _check_banned(takeaway, rules, module_id, "takeaways", out)
        if len(module["questions"]) < MIN_QUESTIONS:
            out.append(
                finding(module_id, "quiz", "major", "quiz_error",
                        f"Fewer than {MIN_QUESTIONS} questions.", "Add questions.")
            )
        for number, question in enumerate(module["questions"], start=1):
            location = f"question {number}"
            options = [question[f"option_{letter}"] for letter in "abcd"]
            if not question["stem"].strip() or not all(option.strip() for option in options):
                out.append(finding(module_id, location, "major", "quiz_error", "Empty question or option."))
            if len({normalize(option) for option in options}) != 4:
                out.append(finding(module_id, location, "major", "quiz_error", "Duplicate answer options."))
            if not question["rationale"].strip():
                out.append(finding(module_id, location, "major", "quiz_error", "No rationale for the answer."))
            _check_reference(question["source"], index, module_id, location, out)
            answer = question[f"option_{question['correct'].lower()}"]
            _check_numbers(answer, index, module_id, f"{location} (correct answer)", out)
            _check_links("\n".join([question["stem"], *options, question["rationale"]]), index, module_id, location, out)
            # Wrong options are wrong on purpose, so they are not scanned for banned phrases.
            _check_banned(f"{answer}\n{question['rationale']}", rules, module_id, location, out)
    return modules, out


def load_rules(path: Path) -> dict:
    rules = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    for key in ("version", "disclaimer", "banned_patterns", "review_rules"):
        if key not in rules:
            raise ValueError(f"{path}: missing key {key!r}")
    for rule in rules["banned_patterns"]:
        re.compile(rule["pattern"])
        if rule["severity"] not in ("blocker", "major", "minor"):
            raise ValueError(f"{path}: rule {rule['id']} has an unknown severity")
    return rules
