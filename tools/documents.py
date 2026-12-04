"""Read business documents, split them into traceable sections, and screen them
before anything is sent to a model.

Nothing is ever truncated: unreadable or oversized input is rejected.
"""

from __future__ import annotations

import html
import re
from pathlib import Path

from tools.audit import file_hash

SUPPORTED_SUFFIXES = (".md", ".txt", ".docx", ".pdf")
MAX_TOTAL_CHARS = 300_000
MAX_CHUNK_CHARS = 4_000

ZERO_WIDTH = re.compile("[​-‏‪-‮⁠⁦-⁩﻿]")
HTML_COMMENT = re.compile(r"<!--(.*?)-->", re.DOTALL)
DELIMITER_TAG = re.compile(r"<(?=\s*/?\s*(?:source_documents|document|chunk)\b)", re.IGNORECASE)
HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*)$")

SSN = re.compile(r"(?<![\d-])\d{3}-\d{2}-\d{4}(?![\d-])")
CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(
    r"(?<![\d-])(?:\+\d{1,3}[ .-]?)?(?:\(\d{2,4}\)[ .-]?|\d{2,4}[ .-])\d{3,4}[ .-]\d{4}(?![\d-])"
)
CONFIDENTIAL = re.compile(
    r"\b(?:strictly confidential|confidential|restricted|internal use only)\b", re.IGNORECASE
)
INJECTION = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"ignore\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier)\s+(?:instructions|rules|prompts?)",
        r"disregard\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier)?\s*(?:instructions|rules)",
        r"\byou\s+are\s+now\s+(?:a|an|the)\b",
        r"\bsystem\s+prompt\b",
        r"do\s+not\s+(?:tell|inform|alert)\s+the\s+(?:user|reviewer|designer)",
    )
]


class DocumentError(Exception):
    pass


def _flag(kind: str, level: str, doc_id: str, detail: str, chunk_id: str = "") -> dict:
    return {"kind": kind, "level": level, "doc_id": doc_id, "chunk_id": chunk_id, "detail": detail}


def _read_docx(path: Path, doc_id: str, flags: list[dict]) -> str:
    from docx import Document
    from docx.table import Table

    lines: list[str] = []
    for block in Document(str(path)).iter_inner_content():
        if isinstance(block, Table):
            for row in block.rows:
                lines.append(" | ".join(cell.text.strip() for cell in row.cells))
            lines.append("")
            continue
        hidden = "".join(run.text for run in block.runs if run.font.hidden)
        if hidden.strip():
            flags.append(
                _flag("hidden_content", "warn", doc_id, f"Hidden Word text removed: {hidden[:120]!r}")
            )
            text = "".join(run.text for run in block.runs if not run.font.hidden)
        else:
            text = block.text
        style = block.style.name if block.style is not None else ""
        if not text.strip():
            lines.append("")
        elif style.startswith("Heading") or style == "Title":
            lines.append(f"# {text.strip()}")
        elif style.startswith("List"):
            lines.append(f"- {text.strip()}")
        else:
            lines.extend([text.strip(), ""])
    return "\n".join(lines)


def _read_pdf(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if reader.is_encrypted and not reader.decrypt(""):
        raise DocumentError(f"{path.name}: the PDF is password protected.")
    pages = [(page.extract_text() or "").strip() for page in reader.pages]
    if sum(len(page) for page in pages) < 20:
        raise DocumentError(
            f"{path.name}: no extractable text. Scanned or image-only PDFs are not supported."
        )
    parts = []
    for number, page in enumerate(pages, start=1):
        if page:
            page = re.sub(r"(?<=[a-z])-\n(?=[a-z])", "", page)
            parts.append(f"# Page {number}\n{page}")
    return "\n\n".join(parts)


def _sanitize(text: str, doc_id: str, flags: list[dict]) -> str:
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    if ZERO_WIDTH.search(text):
        flags.append(_flag("zero_width", "warn", doc_id, "Invisible or direction-control characters removed."))
        text = ZERO_WIDTH.sub("", text)
    for comment in HTML_COMMENT.findall(text):
        flags.append(
            _flag("hidden_content", "warn", doc_id, f"Hidden comment removed: {comment.strip()[:120]!r}")
        )
    text = HTML_COMMENT.sub("", text)
    if DELIMITER_TAG.search(text):
        flags.append(_flag("delimiter_tag", "warn", doc_id, "Text imitating prompt delimiters was neutralised."))
        text = DELIMITER_TAG.sub("‹", text)
    # Markdown emphasis would stop verbatim quotes from matching.
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"(?<!\w)__(.+?)__(?!\w)", r"\1", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])", r"\1", text)
    text = text.replace("`", "")
    return re.sub(r"(?m)^\s{0,3}>\s?", "", text)


def _split_long(body: str) -> list[str]:
    """Split an oversized section at paragraph, line or word boundaries."""
    if len(body) <= MAX_CHUNK_CHARS:
        return [body]
    for separator in ("\n\n", "\n", " "):
        pieces = body.split(separator)
        if len(pieces) > 1:
            parts: list[str] = []
            current = ""
            for piece in pieces:
                candidate = f"{current}{separator}{piece}" if current else piece
                if len(candidate) > MAX_CHUNK_CHARS and current:
                    parts.append(current)
                    current = piece
                else:
                    current = candidate
            parts.append(current)
            return [chunk for part in parts for chunk in _split_long(part.strip()) if chunk]
    return [body[i : i + MAX_CHUNK_CHARS] for i in range(0, len(body), MAX_CHUNK_CHARS)]


def split_into_chunks(text: str, doc_id: str) -> list[dict]:
    sections: list[tuple[str, list[str]]] = [("Introduction", [])]
    for line in text.split("\n"):
        match = HEADING.match(line)
        if match:
            sections.append((match.group(1).strip() or "Untitled", []))
        else:
            sections[-1][1].append(line)
    chunks: list[dict] = []
    for heading, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            continue
        for part in _split_long(body):
            chunks.append({"chunk_id": f"{doc_id}-S{len(chunks) + 1}", "heading": heading, "text": part})
    return chunks


def load_documents(paths: list[str]) -> tuple[list[dict], list[dict]]:
    """Return (documents, flags raised while reading)."""
    if not paths:
        raise DocumentError("No input documents were given.")
    documents: list[dict] = []
    flags: list[dict] = []
    total = 0
    for number, raw in enumerate(paths, start=1):
        path = Path(raw)
        doc_id = f"D{number}"
        if not path.is_file():
            raise DocumentError(f"File not found: {path}")
        suffix = path.suffix.lower()
        if suffix not in SUPPORTED_SUFFIXES:
            raise DocumentError(
                f"{path.name}: unsupported file type. Supported: {', '.join(SUPPORTED_SUFFIXES)}"
            )
        try:
            if suffix == ".docx":
                text = _read_docx(path, doc_id, flags)
            elif suffix == ".pdf":
                text = _read_pdf(path)
            else:
                text = path.read_text(encoding="utf-8-sig")
        except DocumentError:
            raise
        except Exception as exc:  # parser libraries raise many types
            raise DocumentError(f"{path.name}: could not be read ({type(exc).__name__}: {exc})") from exc
        chunks = split_into_chunks(_sanitize(text, doc_id, flags), doc_id)
        if not chunks:
            raise DocumentError(f"{path.name}: no text found.")
        total += sum(len(chunk["text"]) for chunk in chunks)
        documents.append(
            {"doc_id": doc_id, "filename": path.name, "sha256": file_hash(path), "chunks": chunks}
        )
    if total > MAX_TOTAL_CHARS:
        raise DocumentError(
            f"The documents hold {total:,} characters; the limit is {MAX_TOTAL_CHARS:,}. "
            "Split them into separate courses. Nothing was truncated."
        )
    return documents, flags


def _mask(value: str) -> str:
    return "*" * max(len(value) - 4, 0) + value[-4:]


def _luhn(number: str) -> bool:
    digits = [int(d) for d in number if d.isdigit()]
    if not 13 <= len(digits) <= 19 or len(set(digits)) == 1:
        return False
    total = 0
    for position, digit in enumerate(reversed(digits)):
        if position % 2:
            digit = digit * 2 - 9 if digit > 4 else digit * 2
        total += digit
    return total % 10 == 0


def screen_documents(documents: list[dict]) -> list[dict]:
    """Look for data that must not leave the company, and for prompt injection.

    These are heuristics. They reduce risk; they do not remove it.
    """
    flags: list[dict] = []
    for document in documents:
        doc_id = document["doc_id"]
        for chunk in document["chunks"]:
            text = f"{chunk['heading']}\n{chunk['text']}"
            where = chunk["chunk_id"]
            for match in SSN.finditer(text):
                flags.append(_flag("sensitive_data", "block", doc_id, f"Possible US SSN {_mask(match.group())}", where))
            for match in CARD.finditer(text):
                if _luhn(match.group()):
                    flags.append(
                        _flag("sensitive_data", "block", doc_id, f"Possible payment card number {_mask(match.group())}", where)
                    )
            for label, pattern in (("email address", EMAIL), ("phone number", PHONE)):
                for match in pattern.finditer(text):
                    flags.append(_flag("contact_info", "warn", doc_id, f"Contains an {label}: {_mask(match.group())}", where))
            marking = CONFIDENTIAL.search(text)
            if marking:
                flags.append(_flag("confidential_marking", "warn", doc_id, f"Marked {marking.group()!r}", where))
            for pattern in INJECTION:
                match = pattern.search(text)
                if match:
                    flags.append(
                        _flag("possible_injection", "warn", doc_id, f"Instruction-like text: {match.group()!r}", where)
                    )
    return flags


def render_source_block(documents: list[dict]) -> str:
    """The shared, byte-stable source block sent with every model call."""
    lines = ["<source_documents>"]
    for document in documents:
        lines.append(f'<document id="{document["doc_id"]}" filename="{html.escape(document["filename"])}">')
        for chunk in document["chunks"]:
            lines.append(f'<chunk id="{chunk["chunk_id"]}" heading="{html.escape(chunk["heading"])}">')
            lines.append(chunk["text"])
            lines.append("</chunk>")
        lines.append("</document>")
    lines.append("</source_documents>")
    return "\n".join(lines)
