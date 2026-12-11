"""Persistent state: jobs already handled, hook types used per day, Slack outbox.

v2 changes (backwards compatible with v1 files):
* writes are atomic (temp file + rename) and can be wrapped in an exclusive lock
  (``with State.open(path) as st``) so the fetcher, the writer and the Slack sync
  never lose each other's updates;
* an outbox per job (``pending`` -> ``sent`` | ``uncertain``) makes notifications
  idempotent: a job is marked *before* posting, so a crash or a network error can
  never produce a second Slack message for the same job;
* passing jobs that did not fit in this run's brief budget are stored as ``queued``:
  they are not "seen", so they compete again next run, and the count of runs they
  waited is kept for the dashboard.
"""

from __future__ import annotations

import contextlib
import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterator

from .store import atomic_write, locked

STATE_VERSION = 2
NOT_SEEN_STAGES = {"queued"}


class State:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        self.seen: dict[str, dict] = data.get("seen", {})
        self.hooks: dict[str, list[str]] = data.get("hooks", {})
        self.alerts: dict[str, list[dict]] = data.get("alerts", {})      # day -> alerts sent (quota ledger)
        self.clients: dict[str, list[dict]] = data.get("clients", {})    # client key -> postings (reposts)

    @classmethod
    @contextlib.contextmanager
    def open(cls, path: str | Path, timeout: float | None = 120) -> Iterator["State"]:
        """Load, yield and save under an exclusive lock."""
        with locked(path, timeout=timeout):
            st = cls(path)
            yield st
            st.save()

    # ------------------------------------------------------------------ seen

    def is_seen(self, job_id: str) -> bool:
        info = self.seen.get(job_id)
        return info is not None and info.get("stage") not in NOT_SEEN_STAGES

    def mark(self, job_id: str, **info) -> None:
        entry = self.seen.setdefault(job_id, {"first_seen": datetime.now(timezone.utc).isoformat()})
        entry.update(info)

    def queue(self, job_id: str, run: str, score: float) -> None:
        """A passing job that did not get a brief this run."""
        entry = self.seen.setdefault(job_id, {"first_seen": datetime.now(timezone.utc).isoformat()})
        if entry.get("stage") not in (None, "queued"):
            return
        entry.update(stage="queued", score=score, last_run=run, queued_runs=entry.get("queued_runs", 0) + 1)

    # ------------------------------------------------------------------ outbox

    def outbox(self, job_id: str) -> str | None:
        return (self.seen.get(job_id) or {}).get("outbox")

    def outbox_begin(self, job_id: str, kind: str) -> None:
        self.mark(job_id, outbox="pending", outbox_kind=kind,
                  outbox_at=datetime.now(timezone.utc).isoformat())

    def outbox_done(self, job_id: str, ok: bool, ref: str | None = None) -> None:
        self.mark(job_id, outbox="sent" if ok else "uncertain", outbox_ref=ref)

    # ------------------------------------------------------------------ hooks

    def hooks_today(self, day: date | None = None) -> list[str]:
        return self.hooks.get((day or date.today()).isoformat(), [])

    def use_hook(self, hook: str, day: date | None = None) -> None:
        self.hooks.setdefault((day or date.today()).isoformat(), []).append(hook)

    # ------------------------------------------------------------------ io

    def save(self) -> None:
        keep = sorted(self.hooks)[-14:]      # keep only the last 14 days of hook history
        self.hooks = {k: self.hooks[k] for k in keep}
        data = {"version": STATE_VERSION, "seen": self.seen, "hooks": self.hooks}
        if self.alerts:
            data["alerts"] = self.alerts
        if self.clients:
            data["clients"] = self.clients
        atomic_write(self.path, json.dumps(data, indent=2, ensure_ascii=False))
