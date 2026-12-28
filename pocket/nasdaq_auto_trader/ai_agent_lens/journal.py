"""External JSONL journal for stage-1 lens evaluations.

The default path is ``logs/ai_agent_lens_journal.jsonl``. ``logs/`` is gitignored.
Callers can point the journal at any path outside this package. Every record is
forced to ``submitted_order: false`` and promotion stage 1.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


JOURNAL_SCHEMA = "nasdaq-ai-lens-journal/v1"


class JournalPathError(ValueError):
    """Raised when a journal would be written inside the package source."""


def default_journal_path() -> Path:
    """Return the configured external journal path."""

    override = os.environ.get("NASDAQ_AI_LENS_JOURNAL_PATH")
    if override:
        return Path(override)
    return Path("logs") / "ai_agent_lens_journal.jsonl"


class TradeJournal:
    """Append-only journal of setups, debates, vetoes, halts and paper trades."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_journal_path()
        _assert_external(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.records = 0

    def write(self, record: dict[str, Any]) -> None:
        """Append one JSON object. Live-order flags cannot be recorded as true."""

        payload = dict(record)
        payload["schema"] = JOURNAL_SCHEMA
        payload["stage"] = 1
        payload["submitted_order"] = False
        line = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
            default=str,
        )
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
        self.records += 1

    def read_records(self) -> list[dict[str, Any]]:
        """Return every journal object currently on disk."""

        if not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line:
                records.append(json.loads(line))
        return records


def _assert_external(path: Path) -> None:
    resolved = path.resolve()
    package = Path(__file__).resolve().parent
    if resolved == package or package in resolved.parents:
        raise JournalPathError(
            "the trade journal must live outside the ai_agent_lens package"
        )
