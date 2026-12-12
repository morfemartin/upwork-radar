"""Append-only event log, partitioned per producer and month.

    events/<producer>/<YYYY-MM>.jsonl

One producer writes one partition, so concurrent agents never write the same file
(no merge conflicts in git, no interleaved lines). Appends are idempotent by
``event_id``. Everything else (SQLite cache, dashboard, learning) is derived from
these files and can be rebuilt from scratch.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Iterator

from .contracts import Event
from .privacy import assert_storable
from .store import locked


class EventLog:
    def __init__(self, root: str | Path, privacy_scope: str = "S"):
        """``privacy_scope`` is what this store may hold: "S" (shared ops repo) or "P"
        (a person's private store). X is never storable anywhere."""
        self.root = Path(root)
        self.scope = privacy_scope

    def partition(self, e: Event) -> Path:
        return self.root / e.producer / f"{e.ts:%Y-%m}.jsonl"

    def _ids(self, path: Path) -> set[str]:
        if not path.exists():
            return set()
        ids = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                ids.add(json.loads(line)["event_id"])
        return ids

    def append(self, events: Iterable[Event]) -> int:
        """Append new events; returns how many were actually written."""
        by_part: dict[Path, list[Event]] = {}
        for e in events:
            assert_storable(e, self.scope)
            by_part.setdefault(self.partition(e), []).append(e)
        written = 0
        for path, evs in by_part.items():
            with locked(path):
                seen = self._ids(path)
                lines = []
                for e in evs:
                    if e.event_id in seen:
                        continue
                    seen.add(e.event_id)
                    lines.append(e.model_dump_json())
                if lines:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("a", encoding="utf-8") as fh:
                        fh.write("\n".join(lines) + "\n")
                    written += len(lines)
        return written

    def read(self, producer: str | None = None) -> Iterator[Event]:
        if not self.root.exists():
            return
        pattern = f"{producer}/*.jsonl" if producer else "*/*.jsonl"
        for f in sorted(self.root.glob(pattern)):
            for line in f.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    yield Event.model_validate_json(line)

    def all_sorted(self) -> list[Event]:
        return sorted(self.read(), key=lambda e: (e.ts, e.event_id))
