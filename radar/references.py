"""Archive of proposals we actually sent, used two ways:

1. References: for a new job, the most similar past proposals (won and interviewed first), so the
   person drafting starts from what already worked for us.
2. Learning: every archived proposal becomes ``proposal_submitted`` + its outcome event, so `radar
   report` / calibration count real results.

One Markdown file per proposal, front-matter + the cover letter:

    ---
    job_id: "2121759366414885560"     # Upwork job id (or proposal id when the job is gone)
    title: Motion graphics designer for SaaS launch
    lane: motion_ui
    identity: rafnel_freelancer       # who sent it
    profile: rafnel                   # holder (privacy: only their authorised sync writes here)
    submitted: 2026-11-20
    rate: 45                          # hourly offered, or
    bid: 1200                         # fixed bid
    outcome: interview                # sent | viewed | interview | won | lost | no_reply
    ---
    Hi ..., <cover letter>

Deterministic: no model, no network. Reads only the archive directory.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

from .config import Config
from .contracts import Event
from .tracking import OUTCOME_EVENT

OUTCOME_RANK = {"won": 1.3, "interview": 1.15, "viewed": 1.0, "sent": 0.95, "no_reply": 0.9, "lost": 0.9}
_WORD = re.compile(r"[a-z][a-z0-9+#-]{3,}")
STOP = set("""with that this from your have will they them their there what when where which while
would could should about into over more most need needs looking project work help also some such
like just very than then only each other able make made using used want wants hello thanks
experience experienced someone team brand company business""".split())


def tokens(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in STOP}


def read(path: Path) -> dict | None:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return None
    _, fm, body = text.split("---", 2)
    meta = yaml.safe_load(fm) or {}
    meta["path"] = str(path)
    meta["body"] = body.strip()
    return meta


def load(directory: str | Path | None) -> list[dict]:
    d = Path(directory) if directory else None
    if not d or not d.is_dir():
        return []
    out = [read(p) for p in sorted(d.rglob("*.md"))]
    return [m for m in out if m]


def archive_dir(cfg: Config) -> Path | None:
    rel = cfg.features.proposals_dir
    return (Path(cfg.root or ".") / rel).resolve() if rel else None


def similar(job_text: str, lane: str | None, archive: list[dict], k: int = 3) -> list[dict]:
    """Top-k past proposals by vocabulary overlap with the job (title weighs double), same line
    first, then weighted by how far that proposal got."""
    jt = tokens(job_text)
    if not jt:
        return []
    scored = []
    for m in archive:
        title = tokens(str(m.get("title", "")))
        body = tokens(str(m.get("job_text", "")) + " " + m.get("body", ""))
        overlap = 2 * len(jt & title) + len(jt & body)
        if overlap == 0:
            continue
        sim = overlap / (len(jt) + 1)
        if lane and m.get("lane") == lane:
            sim += 0.2
        sim *= OUTCOME_RANK.get(str(m.get("outcome", "sent")), 0.95)
        scored.append((round(sim, 3), m))
    scored.sort(key=lambda x: -x[0])
    return [{**m, "similarity": s} for s, m in scored[:k]]


def _ts(v) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
    if isinstance(v, str) and v:
        try:
            return _ts(datetime.fromisoformat(v.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def to_events(archive: list[dict]) -> list[Event]:
    """proposal_submitted (+ outcome) per archived proposal. Deterministic ids: re-importing is a no-op."""
    events: list[Event] = []
    for m in archive:
        jid, ts = str(m.get("job_id") or ""), _ts(m.get("submitted"))
        if not jid or not ts:
            continue
        payload = {k: m[k] for k in ("lane", "identity", "rate", "bid") if m.get(k) is not None}
        prof = m.get("profile")
        events.append(Event(ts=ts, producer="archive", type="proposal_submitted", job_id=jid, profile=prof,
                            payload={**payload, "key": f"archive-sent-{jid}"}))
        outcome = str(m.get("outcome") or "sent")
        etype = OUTCOME_EVENT.get(outcome)
        if etype and etype != "proposal_submitted":
            when = _ts(m.get("outcome_at")) or ts
            events.append(Event(ts=when, producer="archive", type=etype, job_id=jid, profile=prof,
                                payload={**payload, "key": f"archive-{outcome}-{jid}"}))
    return events


def stats(archive: list[dict]) -> dict[str, dict[str, int]]:
    """Outcome counts per line: what has worked for us so far."""
    out: dict[str, dict[str, int]] = {}
    for m in archive:
        lane = str(m.get("lane") or "?")
        oc = str(m.get("outcome") or "sent")
        out.setdefault(lane, {}).setdefault(oc, 0)
        out[lane][oc] += 1
    return out
