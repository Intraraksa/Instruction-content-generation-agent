"""Review packets for humans, and the published Word and CSV files."""

from __future__ import annotations

import csv
import json
import os
import shutil
from pathlib import Path

from docx import Document
from docx.shared import Pt

from tools.audit import AuditLog, course_hash, file_hash, usage_totals
from tools.checks import SourceIndex, module_id_for, summarize

WATERMARK = "FAKE LLM - TEST OUTPUT"
CSV_COLUMNS = (
    "question_id", "module_id", "module_title", "objective_id", "objective", "question_type",
    "question_text", "option_a", "option_b", "option_c", "option_d", "correct_option",
    "rationale", "difficulty", "points", "source_document", "source_section", "source_quote",
)
OBJECTIVES_FILE = "objectives.json"
MODULES_FILE = "modules.json"


class PublishError(Exception):
    pass


def ordered(modules: dict) -> list[tuple[str, dict]]:
    def key(item):
        digits = item[0].lstrip("M")
        return (0, int(digits)) if digits.isdigit() else (1, 0)

    return sorted(modules.items(), key=key)


def objectives_editable(plan: dict) -> dict:
    """The plan without the IDs, which code assigns."""
    objectives = [{k: v for k, v in o.items() if k != "id"} for o in plan["objectives"]]
    return {**plan, "objectives": objectives}


def _write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _finding_lines(findings: list[dict]) -> list[str]:
    if not findings:
        return ["No findings."]
    rank = {"blocker": 0, "major": 1, "minor": 2}
    lines = []
    for item in sorted(findings, key=lambda f: rank[f["severity"]]):
        rule = f" [{item['rule_id']}]" if item["rule_id"] else ""
        fix = f" Fix: {item['suggested_fix']}" if item["suggested_fix"] else ""
        lines.append(
            f"- **{item['severity'].upper()}** ({item['origin']}) {item['module_id']} "
            f"{item['location']}{rule}: {item['explanation']}{fix}"
        )
    return lines


def _flag_lines(flags: list[dict]) -> list[str]:
    if not flags:
        return ["None."]
    return [f"- **{f['level']}** {f['kind']} {f['chunk_id'] or f['doc_id']}: {f['detail']}" for f in flags]


def _source_lines(refs: list[dict], index: SourceIndex) -> list[str]:
    lines = []
    for ref in refs:
        filename, heading = index.describe(ref["chunk_id"])
        lines.append(f"> \"{ref['quote']}\"  \n> {filename}, {heading} ({ref['chunk_id']})")
        lines.append("")
    return lines


def write_objectives_packet(
    review_dir: Path, plan: dict, findings: list[dict], flags: list[dict], documents: list[dict], fake: bool
) -> None:
    review_dir.mkdir(parents=True, exist_ok=True)
    index = SourceIndex(documents)
    lines = [f"# Gate 1: review objectives - {plan['title']}", ""]
    if fake:
        lines += [f"**{WATERMARK}**", ""]
    lines += [f"Audience: {plan['audience']}", "", plan["summary"], "", "## Objectives", ""]
    for objective in plan["objectives"]:
        lines += [f"### {objective['id']} ({objective['bloom_level']}) {objective['statement']}", ""]
        lines += _source_lines(objective["sources"], index)
    lines += ["## Check findings", "", *_finding_lines(findings), ""]
    lines += ["## Document screening", "", *_flag_lines(flags), ""]
    lines += ["To change anything, edit objectives.json and run the `edit` command."]
    (review_dir / "objectives.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    _write_json(review_dir / OBJECTIVES_FILE, objectives_editable(plan))


def write_final_packet(
    review_dir: Path,
    plan: dict,
    modules: dict,
    findings: list[dict],
    flags: list[dict],
    documents: list[dict],
    fake: bool,
) -> None:
    review_dir.mkdir(parents=True, exist_ok=True)
    index = SourceIndex(documents)
    counts = summarize(findings)
    lines = [f"# Gate 2: review final draft - {plan['title']}", ""]
    if fake:
        lines += [f"**{WATERMARK}**", ""]
    lines += [
        f"Open findings: {counts['blocker']} blocker, {counts['major']} major, {counts['minor']} minor.",
        "",
        "## Findings",
        "",
        *_finding_lines(findings),
        "",
    ]
    objectives = {module_id_for(o["id"]): o for o in plan["objectives"]}
    for module_id, module in ordered(modules):
        objective = objectives.get(module_id)
        lines += [f"## {module_id}: {module['title']}", ""]
        if objective:
            lines += [f"Objective {objective['id']}: {objective['statement']}", ""]
        for section in module["sections"]:
            lines += [f"### {section['heading']}", "", section["body"], ""]
            lines += _source_lines(section["sources"], index)
        lines += ["### Key takeaways", "", *[f"- {t}" for t in module["key_takeaways"]], "", "### Quiz", ""]
        for number, question in enumerate(module["questions"], start=1):
            lines += [f"**{module_id}-Q{number}** ({question['difficulty']}) {question['stem']}", ""]
            for letter in "ABCD":
                mark = " **(correct)**" if question["correct"] == letter else ""
                lines.append(f"- {letter}. {question[f'option_{letter.lower()}']}{mark}")
            lines += ["", f"Rationale: {question['rationale']}", ""]
            lines += _source_lines([question["source"]], index)
    lines += ["## Document screening", "", *_flag_lines(flags), ""]
    lines += ["To change anything, edit modules.json and run the `edit` command."]
    (review_dir / "preview.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    _write_json(review_dir / MODULES_FILE, dict(ordered(modules)))


def sanitize_cell(value) -> str:
    """Stop spreadsheet programs from running a cell as a formula."""
    text = str(value)
    return f"'{text}" if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def quiz_rows(plan: dict, modules: dict, documents: list[dict], fake: bool) -> list[dict]:
    index = SourceIndex(documents)
    objectives = {module_id_for(o["id"]): o for o in plan["objectives"]}
    rows = []
    for module_id, module in ordered(modules):
        objective = objectives.get(module_id, {"id": "", "statement": ""})
        for number, question in enumerate(module["questions"], start=1):
            filename, heading = index.describe(question["source"]["chunk_id"])
            stem = f"[{WATERMARK}] {question['stem']}" if fake else question["stem"]
            row = {
                "question_id": f"{module_id}-Q{number}",
                "module_id": module_id,
                "module_title": module["title"],
                "objective_id": objective["id"],
                "objective": objective["statement"],
                "question_type": "multiple_choice",
                "question_text": stem,
                "option_a": question["option_a"],
                "option_b": question["option_b"],
                "option_c": question["option_c"],
                "option_d": question["option_d"],
                "correct_option": question["correct"],
                "rationale": question["rationale"],
                "difficulty": question["difficulty"],
                "points": 1,
                "source_document": filename,
                "source_section": heading,
                "source_quote": question["source"]["quote"],
            }
            rows.append({key: sanitize_cell(value) for key, value in row.items()})
    return rows


def write_quiz_csv(path: Path, rows: list[dict]) -> None:
    # utf-8-sig so that Excel shows non-ASCII characters correctly.
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def _new_document(title: str, fake: bool) -> Document:
    document = Document()
    document.styles["Normal"].font.size = Pt(11)
    if fake:
        document.sections[0].header.paragraphs[0].text = WATERMARK
        document.add_paragraph(WATERMARK).runs[0].bold = True
    document.add_heading(title, level=0)
    return document


def _table(document, header: list[str], rows: list[list[str]]) -> None:
    table = document.add_table(rows=1, cols=len(header))
    table.style = "Light Grid Accent 1"
    for cell, text in zip(table.rows[0].cells, header):
        cell.text = text
    for row in rows:
        for cell, text in zip(table.add_row().cells, row):
            cell.text = str(text)


def write_course_docx(
    path: Path, plan: dict, modules: dict, documents: list[dict], approval: dict, disclaimer: str, fake: bool
) -> None:
    index = SourceIndex(documents)
    document = _new_document(plan["title"], fake)
    document.add_paragraph(f"Approved by {approval['reviewer']} on {approval['time'][:10]} (UTC).")
    document.add_paragraph(disclaimer).italic = True
    document.add_paragraph(f"Audience: {plan['audience']}")
    document.add_paragraph(plan["summary"])
    document.add_heading("Learning objectives", level=1)
    for objective in plan["objectives"]:
        document.add_paragraph(objective["statement"], style="List Number")
    objectives = {module_id_for(o["id"]): o for o in plan["objectives"]}
    for number, (module_id, module) in enumerate(ordered(modules), start=1):
        document.add_heading(f"Module {number}: {module['title']}", level=1)
        if module_id in objectives:
            document.add_paragraph(f"Learning objective: {objectives[module_id]['statement']}")
        for section in module["sections"]:
            document.add_heading(section["heading"], level=2)
            for paragraph in section["body"].split("\n"):
                if paragraph.strip():
                    document.add_paragraph(paragraph.strip())
            places = sorted({", ".join(index.describe(r["chunk_id"])) for r in section["sources"]})
            document.add_paragraph().add_run(f"Source: {'; '.join(places)}").italic = True
        document.add_heading("Key takeaways", level=2)
        for takeaway in module["key_takeaways"]:
            document.add_paragraph(takeaway, style="List Bullet")
        document.add_heading("Knowledge check", level=2)
        for count, question in enumerate(module["questions"], start=1):
            document.add_paragraph(f"{count}. {question['stem']}")
            for letter in "ABCD":
                document.add_paragraph(f"{letter}. {question[f'option_{letter.lower()}']}", style="List Bullet 2")
    document.save(str(path))


def write_review_report(
    path: Path,
    run_id: str,
    plan: dict,
    modules: dict,
    documents: list[dict],
    findings: list[dict],
    history: list[dict],
    flags: list[dict],
    approvals: dict,
    events: list[dict],
    rules_version: str,
    fake: bool,
) -> None:
    index = SourceIndex(documents)
    report = _new_document(f"Review report: {plan['title']}", fake)
    started = next((e for e in events if e["event"] == "run_started"), {})
    report.add_paragraph(f"Run: {run_id}")
    report.add_paragraph(
        f"Model backend: {started.get('backend', '?')} ({started.get('model', '?')}). "
        f"Prompt version: {started.get('prompt_version', '?')}. Rules version: {rules_version}."
    )

    report.add_heading("Source documents", level=1)
    _table(report, ["Document", "SHA-256"], [[d["filename"], d["sha256"]] for d in documents])

    report.add_heading("Approvals", level=1)
    _table(
        report,
        ["Gate", "Reviewer", "Time", "Minutes", "Override reason"],
        [
            [gate, a["reviewer"], a["time"], a["minutes"] if a["minutes"] is not None else "", a["override_reason"]]
            for gate, a in approvals.items()
        ],
    )

    report.add_heading("Traceability", level=1)
    objectives = {module_id_for(o["id"]): o["id"] for o in plan["objectives"]}
    rows = []
    for module_id, module in ordered(modules):
        items = [(f"section {n}", ref) for n, s in enumerate(module["sections"], 1) for ref in s["sources"]]
        items += [(f"question {n}", q["source"]) for n, q in enumerate(module["questions"], 1)]
        for item, ref in items:
            rows.append(
                [objectives.get(module_id, ""), f"{module_id} {item}", ", ".join(index.describe(ref["chunk_id"])), ref["quote"]]
            )
    _table(report, ["Objective", "Item", "Source", "Quote"], rows)

    def findings_table(items: list[dict]) -> None:
        if not items:
            report.add_paragraph("None.")
            return
        _table(
            report,
            ["Severity", "Found by", "Where", "Finding"],
            [[f["severity"], f["origin"], f"{f['module_id']} {f['location']}", f["explanation"]] for f in items],
        )

    report.add_heading("Findings open at approval", level=1)
    findings_table(findings)
    report.add_heading("Findings by check round", level=1)
    for number, entry in enumerate(history, start=1):
        report.add_heading(f"Check round {number}", level=2)
        findings_table(entry["findings"])

    report.add_heading("Document screening", level=1)
    if flags:
        _table(report, ["Level", "Kind", "Where", "Detail"], [[f["level"], f["kind"], f["chunk_id"] or f["doc_id"], f["detail"]] for f in flags])
    else:
        report.add_paragraph("No flags.")

    report.add_heading("Human decisions", level=1)
    decisions = [e for e in events if e["event"] == "decision"]
    _table(
        report,
        ["Time", "Gate", "Action", "Reviewer", "Accepted", "Comment"],
        [
            [e["time"], e["gate"], e["action"], e["reviewer"], "yes" if e["accepted"] else "no",
             e["feedback"] or e["override_reason"] or e["problem"]]
            for e in decisions
        ],
    )

    totals = usage_totals(events)
    minutes = sum(e["minutes"] or 0 for e in decisions if e["accepted"])
    report.add_heading("Effort and cost", level=1)
    report.add_paragraph(f"Reviewer time recorded at the gates: {minutes:g} minutes.")
    report.add_paragraph(
        f"Model calls: {totals['calls']}. Input tokens: {totals['input_tokens']:,}. "
        f"Cache writes: {totals['cache_creation_input_tokens']:,}. Cache reads: {totals['cache_read_input_tokens']:,}. "
        f"Output tokens: {totals['output_tokens']:,}. Estimated cost: ${totals['cost_usd']:.2f}"
        + (f" (excluding {totals['unpriced_calls']} unpriced calls)." if totals["unpriced_calls"] else ".")
    )
    report.save(str(path))


def publish(
    output_dir: Path,
    run_id: str,
    plan: dict,
    modules: dict,
    documents: list[dict],
    findings: list[dict],
    history: list[dict],
    flags: list[dict],
    approvals: dict,
    audit: AuditLog,
    rules: dict,
    fake: bool,
) -> dict:
    """Write the package. Refuses unless a final approval covers exactly this content."""
    approval = approvals.get("final")
    if not approval:
        raise PublishError("There is no final approval.")
    if approval["content_hash"] != course_hash(plan, modules):
        raise PublishError("The content changed after it was approved.")

    target = Path(output_dir) / run_id
    staging = Path(output_dir) / f".{run_id}.partial"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    write_course_docx(staging / "course.docx", plan, modules, documents, approval, rules["disclaimer"], fake)
    write_quiz_csv(staging / "quiz.csv", quiz_rows(plan, modules, documents, fake))
    write_review_report(
        staging / "review_report.docx", run_id, plan, modules, documents, findings, history,
        flags, approvals, audit.read(), rules["version"], fake,
    )
    names = ["course.docx", "quiz.csv", "review_report.docx"]
    audit.write(
        "published",
        content_hash=approval["content_hash"],
        files={name: file_hash(staging / name) for name in names},
    )
    shutil.copyfile(audit.path, staging / "audit.jsonl")
    target.mkdir(parents=True, exist_ok=True)
    outputs = {}
    for name in [*names, "audit.jsonl"]:
        os.replace(staging / name, target / name)
        outputs[name] = str(target / name)
    staging.rmdir()
    return outputs
