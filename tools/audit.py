"""Append-only audit log and content hashing."""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path

_LOCK = threading.Lock()


def content_hash(value) -> str:
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def course_hash(plan: dict, modules: dict) -> str:
    """Hash of exactly what a final approval covers."""
    return content_hash({"plan": plan, "modules": modules})


def file_hash(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class AuditLog:
    """One JSON object per line. Entries are only ever added."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def write(self, event: str, **data) -> dict:
        entry = {"time": now(), "event": event, **data}
        line = json.dumps(entry, ensure_ascii=False, default=str)
        with _LOCK:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        return entry

    def read(self) -> list[dict]:
        if not self.path.is_file():
            return []
        text = self.path.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]


def usage_totals(events: list[dict]) -> dict:
    totals = {
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "cost_usd": 0.0,
        "unpriced_calls": 0,
    }
    for event in events:
        if event["event"] not in ("llm_call", "llm_error"):
            continue
        usage = event.get("usage")
        if event["event"] == "llm_error" and not usage:
            continue
        totals["calls"] += 1
        for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
            totals[key] += (usage or {}).get(key) or 0
        if event.get("cost_usd") is None:
            totals["unpriced_calls"] += 1
        else:
            totals["cost_usd"] += event["cost_usd"]
    totals["cost_usd"] = round(totals["cost_usd"], 4)
    return totals


def save_snapshot(run_dir: Path, value) -> str:
    """Keep every version a reviewer saw, so drafts and approved text can be compared."""
    digest = content_hash(value)
    folder = Path(run_dir) / "snapshots"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{digest}.json").write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return digest
