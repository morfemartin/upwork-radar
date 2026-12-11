"""Opportunity Tracking: one status per job, derived from every source we have.

Sources, merged in time order:
  * state seen.json (v1 or v2): what the radar did (queued, announced, published, archived);
  * outcomes.csv: what the team recorded by hand (legacy);
  * the EventLog: Slack decisions, proposal lifecycle read by each holder's own session.

The status is always *derived*: nothing here is the source of truth, so it can be rebuilt
from scratch. Transitions are validated; an impossible jump (e.g. ``won`` before
``submitted`` was ever seen is allowed, but ``won`` -> ``new`` is not) is kept as an
anomaly instead of silently rewriting history.

Archiving is reversible: ``archive`` remembers the previous stage, ``unarchive`` restores it.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from .contracts import TERMINAL, Event, OpportunityStatus
from .state import State

ORDER: list[str] = [
    "new", "queued", "announced", "drafted", "published",
    "go", "watch", "research",
    "submitted", "viewed", "interview", "offer",
    "won", "lost", "no_reply", "withdrawn", "passed", "archived",
]
RANK = {s: i for i, s in enumerate(ORDER)}

# from-status -> statuses it may move to (besides staying put)
_PIPELINE = {"new", "queued", "announced", "drafted", "published"}
_TRIAGE = {"go", "watch", "research"}
_LIFECYCLE = {"submitted", "viewed", "interview", "offer"}
ALLOWED: dict[str, set[str]] = {
    "new": set(ORDER) - {"new"},
    "queued": set(ORDER) - {"new", "queued"},
    "announced": set(ORDER) - {"new", "queued", "announced"},
    "drafted": set(ORDER) - {"new", "queued", "announced", "drafted"},
    "published": set(ORDER) - _PIPELINE,
    "go": (_TRIAGE | _LIFECYCLE | TERMINAL) - {"go"},
    "watch": (_TRIAGE | _LIFECYCLE | TERMINAL) - {"watch"},
    "research": (_TRIAGE | _LIFECYCLE | TERMINAL) - {"research"},
    "submitted": {"viewed", "interview", "offer", "won", "lost", "no_reply", "withdrawn"},
    "viewed": {"interview", "offer", "won", "lost", "no_reply", "withdrawn"},
    "interview": {"offer", "won", "lost", "no_reply", "withdrawn"},
    "offer": {"won", "lost", "withdrawn"},
    "won": set(),
    "lost": set(),
    "no_reply": {"viewed", "interview", "offer", "won", "lost"},   # a late reply reopens it
    "withdrawn": set(),
    "passed": {"go", "watch", "research", "submitted"},            # a human may change their mind
    "archived": set(ORDER) - {"archived"},                         # unarchive / later activity
}

EVENT_STATUS: dict[str, str] = {
    "job_notified": "announced",
    "brief_created": "drafted",
    "brief_archived": "archived",
    "decision_go": "go",
    "decision_pass": "passed",
    "decision_watch": "watch",
    "decision_research": "research",
    "decision_sent": "submitted",
    "proposal_submitted": "submitted",
    "proposal_viewed": "viewed",
    "interview": "interview",
    "offer": "offer",
    "won": "won",
    "lost": "lost",
    "no_reply": "no_reply",
    "withdrawn": "withdrawn",
}

STAGE_STATUS: dict[str | None, str] = {
    "queued": "queued",
    "announced": "announced",
    "uncertain": "announced",          # Slack may or may not have it: treat as announced, flagged
    "published": "published",
    "archived": "archived",
}

OUTCOME_EVENT: dict[str, str] = {
    "sent": "proposal_submitted",
    "viewed": "proposal_viewed",
    "interview": "interview",
    "won": "won",
    "lost": "lost",
    "no_reply": "no_reply",
    "skipped": "decision_pass",
}


def can_move(a: str, b: str) -> bool:
    return a == b or b in ALLOWED.get(a, set())


@dataclass
class Opportunity:
    job_id: str
    status: str = "new"
    lane: str | None = None
    identity: str | None = None
    assignee: str | None = None
    score: float | None = None
    first_seen: datetime | None = None
    updated: datetime | None = None
    history: list[tuple[datetime, str, str]] = field(default_factory=list)   # (ts, status, source)
    anomalies: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    def move(self, status: str, ts: datetime, source: str) -> None:
        if status not in RANK:
            self.anomalies.append(f"{source}: estado desconocido {status}")
            return
        if status in _PIPELINE and RANK[status] <= RANK[self.status]:
            return          # an echo of a pipeline step already passed (e.g. legacy import): not news
        if not can_move(self.status, status):
            self.anomalies.append(f"{source}: {self.status} -> {status} no es una transición válida")
            return
        if status != self.status:
            self.history.append((ts, status, source))
        self.status = status
        self.updated = ts

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL

    def age_days(self, now: datetime) -> float | None:
        return (now - self.first_seen).total_seconds() / 86400 if self.first_seen else None


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def from_state(state: State) -> dict[str, Opportunity]:
    out: dict[str, Opportunity] = {}
    for jid, info in state.seen.items():
        first = _ts(info.get("first_seen")) or EPOCH
        o = Opportunity(job_id=jid, lane=info.get("lane"), identity=info.get("identity"),
                        assignee=info.get("assignee"), score=info.get("score"), first_seen=first, updated=first)
        stage = info.get("stage")
        if stage is None and info.get("notified"):
            stage = "announced"                     # v1 entries notified before stages existed
        if stage == "archived" and info.get("archived_from"):
            o.move(STAGE_STATUS.get(info["archived_from"], "announced"), first, "state")
        if stage in STAGE_STATUS:
            o.move(STAGE_STATUS[stage], _ts(info.get("archived_at")) or first, "state")
        if stage == "uncertain" or info.get("outbox") == "uncertain":
            o.flags.append("slack_incierto")
        out[jid] = o
    return out


def read_outcomes(path: str | Path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def import_legacy(state: State, outcomes: str | Path | None = None) -> list[Event]:
    """Events equivalent to what state + outcomes.csv already say. Deterministic ids:
    importing twice writes nothing the second time."""
    events: list[Event] = []
    for jid, info in state.seen.items():
        first = _ts(info.get("first_seen")) or EPOCH
        stage = info.get("stage") or ("announced" if info.get("notified") else None)
        base = {"lane": info.get("lane"), "identity": info.get("identity"), "assignee": info.get("assignee"),
                "score": info.get("score")}
        base = {k: v for k, v in base.items() if v is not None}
        if stage in ("announced", "published", "uncertain") or info.get("archived_from") in ("announced", "published"):
            events.append(Event(ts=first, producer="legacy", type="job_notified", job_id=jid,
                                payload={**base, "key": "legacy-notified"}))
        if stage == "published" or info.get("archived_from") == "published":
            events.append(Event(ts=first, producer="legacy", type="brief_created", job_id=jid,
                                payload={"key": "legacy-drafted"}))
        if stage == "archived":
            events.append(Event(ts=_ts(info.get("archived_at")) or first, producer="legacy", type="brief_archived",
                                job_id=jid, payload={"key": "legacy-archived", "reason": info.get("archived_reason")}))
    for i, row in enumerate(read_outcomes(outcomes) if outcomes else []):
        etype = OUTCOME_EVENT.get(row.get("outcome", ""))
        ts = _ts(row.get("timestamp"))
        if not etype or not ts or not row.get("job_id"):
            continue
        payload = {"key": f"legacy-outcome-{row['outcome']}-{ts.strftime('%Y%m%dT%H%M%S')}"}
        for k in ("identity", "lane"):
            if row.get(k):
                payload[k] = row[k]
        events.append(Event(ts=ts, producer="legacy", type=etype, job_id=row["job_id"], payload=payload))
    return events


def derive(state: State | None = None, events: Iterable[Event] = ()) -> dict[str, Opportunity]:
    """Current opportunity per job: state first, then every event in time order."""
    opps = from_state(state) if state is not None else {}
    for e in sorted(events, key=lambda e: (e.ts, e.event_id)):
        if not e.job_id or e.type not in EVENT_STATUS:
            continue
        if e.type == "brief_archived" and state is not None and e.job_id in state.seen \
                and state.seen[e.job_id].get("stage") != "archived":
            continue        # the archive was reverted (`unarchive`): the state is the authority here
        o = opps.get(e.job_id)
        if o is None:
            o = opps[e.job_id] = Opportunity(job_id=e.job_id, first_seen=e.ts, updated=e.ts)
        for k in ("lane", "identity", "assignee"):
            if getattr(o, k) is None and e.payload.get(k):
                setattr(o, k, e.payload[k])
        o.move(EVENT_STATUS[e.type], e.ts, e.producer)
    return opps


def counts(opps: dict[str, Opportunity]) -> dict[str, int]:
    out: dict[str, int] = {}
    for o in opps.values():
        out[o.status] = out.get(o.status, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: RANK.get(kv[0], 99)))


# --------------------------------------------------------------------------- reversible archive

def _legacy_announced(info: dict) -> bool:
    """v1 entries from before stages existed: notified to Slack, no stage recorded."""
    return info.get("notified") is True and not info.get("stage")


def archive_candidates(state: State, stage: str, older_than_days: float, now: datetime | None = None,
                       include_legacy: bool = False) -> list[str]:
    now = now or datetime.now(timezone.utc)
    limit = now - timedelta(days=older_than_days)
    out = []
    for jid, info in state.seen.items():
        legacy = include_legacy and stage == "announced" and _legacy_announced(info)
        if info.get("stage") != stage and not legacy:
            continue
        first = _ts(info.get("first_seen"))
        if first is None or first <= limit:
            out.append(jid)
    return sorted(out)


def archive(state: State, stage: str = "announced", older_than_days: float = 3,
            reason: str = "archived_stale_pre_v2", now: datetime | None = None,
            include_legacy: bool = False) -> list[str]:
    """Mark matching jobs archived, remembering exactly what they were (legacy entries had no stage:
    ``archived_from`` stays empty and ``unarchive`` removes the stage again)."""
    now = now or datetime.now(timezone.utc)
    ids = archive_candidates(state, stage, older_than_days, now, include_legacy)
    for jid in ids:
        info = state.seen[jid]
        info["archived_from"] = info.get("stage")
        info["archived_at"] = now.isoformat()
        info["archived_reason"] = reason
        info["stage"] = "archived"
    return ids


def unarchive(state: State, reason: str) -> list[str]:
    """Undo ``archive`` for one reason: restores the previous stage and removes the marks."""
    ids = []
    for jid, info in state.seen.items():
        if info.get("stage") == "archived" and info.get("archived_reason") == reason:
            prev = info.pop("archived_from", None)
            info.pop("archived_at", None)
            info.pop("archived_reason", None)
            if prev is None:
                info.pop("stage", None)
            else:
                info["stage"] = prev
            ids.append(jid)
    return sorted(ids)


def archive_events(state: State, ids: list[str], producer: str = "radar") -> list[Event]:
    out = []
    for jid in ids:
        info = state.seen[jid]
        ts = _ts(info.get("archived_at")) or datetime.now(timezone.utc)
        out.append(Event(ts=ts, producer=producer, type="brief_archived", job_id=jid,
                         payload={"key": f"archive-{info.get('archived_reason')}",
                                  "reason": info.get("archived_reason"), "from": info.get("archived_from")}))
    return out


__all__ = ["Opportunity", "OpportunityStatus", "derive", "import_legacy", "archive", "unarchive",
           "archive_candidates", "archive_events", "counts", "can_move"]
