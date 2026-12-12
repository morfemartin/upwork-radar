"""Connects Intelligence: what each profile spends on proposals and what it gets back.

Input: raw ``list_freelancer_proposals`` responses saved verbatim by the profile
holder's own session (the radar never calls Upwork and never spends Connects).

Upwork semantics to keep in mind:
* proposal status ``Accepted`` means the proposal was SUBMITTED (accepted by the
  platform), not that the client hired anyone;
* ``connectsBid`` includes any boost; ``boosted`` tells whether a boost was bought;
* ``viewedByClient`` is the first real signal of interest.

Everything is read-only analytics plus guard alerts (playbook §3.3: no boosting;
monthly budget). Proposal data is profile-private (class P): events built here are
P and belong in the holder's private store; the shared dashboard only gets totals.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from pydantic import BaseModel

from .contracts import Event

STATUS_MAP = {
    "accepted": "submitted", "submitted": "submitted", "pending": "submitted", "active": "submitted",
    "interview": "interview", "interviewing": "interview", "messaged": "interview",
    "offer": "offer", "offered": "offer",
    "hired": "won", "won": "won", "activecontract": "won",
    "declined": "lost", "rejected": "lost", "lost": "lost", "archived": "lost", "closed": "lost",
    "withdrawn": "withdrawn", "cancelled": "withdrawn", "canceled": "withdrawn",
}
_STAGE = {"submitted": 0, "viewed": 1, "interview": 2, "offer": 3, "won": 4}


class Proposal(BaseModel):
    proposal_id: str
    job_id: str | None = None
    profile: str
    status: str                    # normalized: submitted | interview | offer | won | lost | withdrawn
    raw_status: str = ""
    connects: int = 0
    boosted: bool = False
    viewed: bool = False
    created: datetime | None = None
    lane: str | None = None

    @property
    def month(self) -> str:
        return f"{self.created:%Y-%m}" if self.created else "?"

    @property
    def reached(self) -> set[str]:
        """Funnel stages this proposal has reached."""
        out = {"submitted"}
        if self.viewed or self.status in ("interview", "offer", "won"):
            out.add("viewed")
        if self.status in ("interview", "offer", "won"):
            out.add("interview")
        if self.status in ("offer", "won"):
            out.add("offer")
        if self.status == "won":
            out.add("won")
        return out


def _get(d: Any, *paths: str) -> Any:
    """First non-null value among dotted paths (keys matched case-insensitively)."""
    for path in paths:
        cur = d
        for part in path.split("."):
            if not isinstance(cur, dict):
                cur = None
                break
            key = next((k for k in cur if k.lower() == part.lower()), None)
            cur = cur.get(key) if key is not None else None
        if cur is not None:
            return cur
    return None


def _bool(v: Any) -> bool:
    if isinstance(v, str):
        return v.strip().lower() in ("true", "yes", "1")
    return bool(v)


def _int(v: Any) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _date(v: Any) -> datetime | None:
    if isinstance(v, dict):
        v = v.get("rawValue") or v.get("displayValue")
    if v is None:
        return None
    if isinstance(v, (int, float)):                       # epoch millis
        return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, tz=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _rows(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("proposals", "items", "results", "edges", "nodes"):
        v = _get(payload, key)
        if isinstance(v, list):
            return [r.get("node", r) if isinstance(r, dict) else r for r in v if isinstance(r, dict)]
    data = _get(payload, "data")
    if data is not None:
        return _rows(data)
    return []


def parse(payload: Any, profile: str) -> list[Proposal]:
    out = []
    for r in _rows(payload):
        pid = _get(r, "id", "proposalId", "proposal_id")
        if pid is None:
            continue
        raw = str(_get(r, "status.status", "status", "proposalStatus") or "")
        status = STATUS_MAP.get(raw.lower().replace(" ", "").replace("_", ""), "submitted")
        out.append(Proposal(
            proposal_id=str(pid),
            job_id=(str(j) if (j := _get(r, "jobId", "job_id", "marketplaceJobPosting.id", "job.id",
                                         "jobPosting.id")) is not None else None),
            profile=profile,
            status=status,
            raw_status=raw,
            connects=_int(_get(r, "connectsBid", "connects_bid", "connects")),
            boosted=_bool(_get(r, "boosted", "isBoosted")),
            viewed=_bool(_get(r, "viewedByClient", "viewed_by_client", "viewed")),
            created=_date(_get(r, "createdDateTime", "auditDetails.createdDateTime", "created", "submittedAt")),
        ))
    return out


def load_dir(path: str | Path, profile: str) -> list[Proposal]:
    """Every *.json in PATH, deduped by proposal id (the latest file wins)."""
    by_id: dict[str, Proposal] = {}
    for f in sorted(Path(path).glob("*.json")):
        for p in parse(json.loads(f.read_text(encoding="utf-8")), profile):
            by_id[p.proposal_id] = p
    return list(by_id.values())


def attach_lanes(proposals: Iterable[Proposal], seen: dict[str, dict]) -> list[Proposal]:
    out = []
    for p in proposals:
        if p.lane is None and p.job_id and p.job_id in seen:
            p = p.model_copy(update={"lane": seen[p.job_id].get("lane")})
        out.append(p)
    return out


# --------------------------------------------------------------------------- analytics

def _bucket() -> dict:
    return {"proposals": 0, "connects": 0, "boosted": 0, "viewed": 0, "interview": 0, "won": 0}


def summarize(proposals: Iterable[Proposal], by: str = "profile") -> dict[str, dict]:
    """Spend and returns grouped by ``profile``, ``lane`` or ``month``."""
    groups: dict[str, dict] = defaultdict(_bucket)
    for p in proposals:
        key = {"profile": p.profile, "lane": p.lane or "?", "month": p.month}[by]
        g = groups[key]
        g["proposals"] += 1
        g["connects"] += p.connects
        g["boosted"] += p.boosted
        for stage in ("viewed", "interview", "won"):
            g[stage] += stage in p.reached
    for g in groups.values():
        for stage in ("viewed", "interview", "won"):
            g[f"connects_per_{stage}"] = round(g["connects"] / g[stage], 1) if g[stage] else None
        g["view_rate"] = round(g["viewed"] / g["proposals"], 3) if g["proposals"] else 0.0
    return dict(sorted(groups.items()))


def guard(proposals: list[Proposal], monthly_budget: int | None = None, min_sample: int = 10,
          month: str | None = None) -> list[str]:
    """Alerts only. The radar never spends and never blocks a human."""
    alerts = []
    boosted = [p for p in proposals if p.boosted]
    if boosted:
        alerts.append(f"{len(boosted)} propuesta(s) con boost: el playbook §3.3 dice no boostear "
                      f"({sum(p.connects for p in boosted)} Connects)")
    by_month = summarize(proposals, by="month")
    if monthly_budget:
        for m, g in by_month.items():
            if month and m != month:
                continue
            if g["connects"] > monthly_budget:
                alerts.append(f"{m}: {g['connects']} Connects gastados, presupuesto {monthly_budget}")
            elif g["connects"] > 0.8 * monthly_budget:
                alerts.append(f"{m}: {g['connects']} Connects, ya en el 80% del presupuesto ({monthly_budget})")
    for lane, g in summarize(proposals, by="lane").items():
        if g["proposals"] >= min_sample and g["viewed"] == 0:
            alerts.append(f"carril {lane}: {g['proposals']} propuestas y ninguna vista ({g['connects']} Connects)")
    return alerts


def to_events(proposals: Iterable[Proposal]) -> list[Event]:
    """Profile-private (P) lifecycle events for the holder's own store."""
    out = []
    for p in proposals:
        if not p.job_id:
            continue
        ts = p.created or datetime(1970, 1, 1, tzinfo=timezone.utc)
        producer = f"{p.profile}-sync"
        common = {"lane": p.lane} if p.lane else {}
        out.append(Event(ts=ts, producer=producer, type="proposal_submitted", job_id=p.job_id, profile=p.profile,
                         privacy="P", payload={**common, "key": "submitted", "connects": p.connects,
                                               "boosted": p.boosted}))
        out.append(Event(ts=ts, producer=producer, type="connects_spent", job_id=p.job_id, profile=p.profile,
                         privacy="P", payload={**common, "key": "spent", "connects": p.connects}))
        for stage, etype in (("viewed", "proposal_viewed"), ("interview", "interview"), ("offer", "offer"),
                             ("won", "won")):
            if stage in p.reached:
                out.append(Event(ts=ts, producer=producer, type=etype, job_id=p.job_id, profile=p.profile,
                                 privacy="P", payload={**common, "key": stage}))
        if p.status in ("lost", "withdrawn"):
            out.append(Event(ts=ts, producer=producer, type=p.status, job_id=p.job_id, profile=p.profile,
                             privacy="P", payload={**common, "key": p.status}))
    return out


def shared_totals(proposals: Iterable[Proposal]) -> dict:
    """The only connects data that may leave the holder's store: aggregate counts."""
    s = summarize(proposals, by="profile")
    return {k: {f: v[f] for f in ("proposals", "connects", "viewed", "interview", "won")} for k, v in s.items()}
