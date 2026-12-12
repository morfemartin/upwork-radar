"""Data contracts shared by every stream of the Commercial Intelligence system.

These models are the only interface between modules that evolve in parallel:
scoring, routing, Slack, tracking, learning and the dashboard all read and write
these shapes and nothing else. Change them only with a version bump.

Privacy classes (enforced by ``privacy.py``):
  S  shared: may live in the team's ops repository.
  P  profile-private: belongs to one person; stored only in that person's private store.
  X  never stored (secrets, credentials, contact data obtained off-platform).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

CONTRACTS_VERSION = "1.0"

Privacy = Literal["S", "P", "X"]
Verdict = Literal["pass", "review", "reject", "unknown"]


# --------------------------------------------------------------------------- policy

class PolicyDecision(BaseModel):
    """Outcome of the policy layer for one job. Every verdict carries its reasons."""
    verdict: Verdict
    reasons: list[str] = Field(default_factory=list)
    policy_version: str
    lane_mode: Literal["core", "exploratory", "legacy"] = "legacy"


# --------------------------------------------------------------------------- provenance

class Source(BaseModel):
    """Where a job was seen: one entry per search that returned it."""
    search_id: str
    run: str
    query: str | None = None
    sort: str | None = None
    fetched_at: datetime | None = None


# --------------------------------------------------------------------------- events

EventType = Literal[
    # pipeline
    "job_seen", "job_scored", "job_notified", "brief_created", "brief_archived",
    # human decisions (Slack reactions or CLI)
    "decision_go", "decision_pass", "decision_watch", "decision_research", "decision_sent",
    # proposal lifecycle, read from Upwork by the profile holder's own session
    "proposal_submitted", "proposal_viewed", "interview", "offer", "won", "lost", "no_reply", "withdrawn",
    # intelligence
    "profile_snapshot", "learning_observation", "learning_hypothesis", "learning_validated",
    "learning_rejected", "connects_spent",
    # health; sync_completed says a holder's read of their own Upwork data finished,
    # so a 0 after it is "no activity" and not "nothing synchronised yet"
    "heartbeat", "sync_completed",
]


class Event(BaseModel):
    """Append-only fact. Identity is deterministic so re-appending is a no-op."""
    event_id: str = ""
    ts: datetime
    producer: str                         # "radar", "slack", "codex", "writer", "<person>-sync", ...
    type: EventType
    job_id: str | None = None
    profile: str | None = None            # person key when the fact belongs to someone
    privacy: Privacy = "S"
    payload: dict[str, Any] = Field(default_factory=dict)
    v: str = CONTRACTS_VERSION

    def model_post_init(self, __context: Any) -> None:
        if not self.event_id:
            self.event_id = make_event_id(self.producer, self.type, self.job_id, self.profile, self.ts,
                                          self.payload.get("key"))


def make_event_id(producer: str, type_: str, job_id: str | None, profile: str | None,
                  ts: datetime, key: Any = None) -> str:
    """Stable id. ``key`` lets a producer say 'this is the same fact' across retries
    (e.g. the Slack message ts); without it the timestamp decides."""
    basis = json.dumps([producer, type_, job_id, profile, key if key is not None else ts.isoformat()],
                       sort_keys=True, default=str)
    return hashlib.sha256(basis.encode()).hexdigest()[:24]


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- opportunity tracking

OpportunityStatus = Literal[
    "new", "queued", "announced", "drafted", "published",      # radar side
    "go", "watch", "research", "passed",                        # human triage
    "submitted", "viewed", "interview", "offer", "won", "lost", "no_reply", "withdrawn",
    "archived",
]

TERMINAL = {"won", "lost", "no_reply", "withdrawn", "passed", "archived"}


# --------------------------------------------------------------------------- professional context

EvidenceLevel = Literal["validated", "demonstrated", "strategic"]
"""
validated     proven on Upwork: contracts and reviews in this lane.
demonstrated  real work exists (portfolio / delivered project) but no Upwork contract yet.
strategic     a direction the person is building towards; no proof shown to clients yet.
"""

LineKind = Literal["core", "expansion"]


class Credibility(BaseModel):
    """Historical Credibility for one lane: what the record proves."""
    contracts: int = 0
    reviews: int = 0
    avg_rating: float | None = None
    last_contract: str | None = None      # ISO date
    earnings_band: str | None = None      # e.g. "10k+"


class Capability(BaseModel):
    """Current Capability for one lane: what the person can deliver today, with evidence."""
    level: EvidenceLevel
    evidence: list[str] = Field(default_factory=list)   # portfolio ids / project ids
    tools: list[str] = Field(default_factory=list)
    note: str = ""


class PositioningLine(BaseModel):
    """Strategic Positioning: a line of business the person is aiming at."""
    kind: LineKind
    lanes: list[str]
    weight: float = Field(ge=0, le=1)     # share of attention this line deserves
    exploratory: bool = False             # expansion lines start exploratory: review-only, capped
    max_alerts_per_day: int | None = None
    min_budget: float | None = None       # profile-level floor for this line (protection, not a target)
    note: str = ""


class ProfileContext(BaseModel):
    """The four-dimension professional model of one person (or the agency)."""
    person: str
    identities: list[str] = Field(default_factory=list)          # sending identities they hold
    credibility: dict[str, Credibility] = Field(default_factory=dict)
    capability: dict[str, Capability] = Field(default_factory=dict)
    positioning: list[PositioningLine] = Field(default_factory=list)
    rate_anchor: float | None = None
    privacy_default: Privacy = "S"
    # the holder's own written consent to share aggregate outcome totals (read-only sync). Off by default.
    sync_authorized: bool = False
    sources: list[str] = Field(default_factory=list)              # snapshot files this was built from
    updated: str | None = None

    def lane_line(self, lane: str) -> PositioningLine | None:
        return next((l for l in self.positioning if lane in l.lanes), None)


class Combo(BaseModel):
    """Collective Capability: a proven or plausible combination of members."""
    id: str
    members: list[str]
    lanes: list[str]
    level: EvidenceLevel
    evidence: list[str] = Field(default_factory=list)
    queries: list[str] = Field(default_factory=list)   # discovery searches for this combination
    note: str = ""


class AgencyContext(BaseModel):
    agency: str
    members: list[str]
    combos: list[Combo] = Field(default_factory=list)
    updated: str | None = None
