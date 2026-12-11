"""Repost detection across runs.

Upwork hides the client id in search results, and a client who reposts a job gets a new job id
and one more ``jobs_posted``. So a repost is recognised by:

* a *client key* that survives reposting: country, spend bucket, rating and review count
  (``jobs_posted`` is left out on purpose, it changes with every posting), used only when the
  client has a record (spend or reviews), because brand-new accounts all look alike;
* a *similar title* (token Jaccard >= ``SIMILARITY``) from the same client key in an earlier run.

The registry lives in the state file (``clients``) and is written by ``radar notify`` for every
job a run scored, so detection works however many runs pass between the two postings.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from .clients import spent_bucket
from .models import Job

SIMILARITY = 0.5
KEEP_DAYS = 120          # registry memory
WINDOW_DAYS = 30         # a posting older than this is a new need, not a repost
PER_KEY = 40
_STOP = {"and", "the", "for", "with", "our", "you", "your", "need", "needed", "looking", "seeking",
         "hiring", "wanted", "who", "can", "from", "into", "this", "that", "new", "a", "an", "of", "to", "in"}
_WORD = re.compile(r"[a-z0-9]+")


def client_key(job: Job) -> str | None:
    c = job.client
    if not (c.total_spent or 0) and not (c.total_reviews or 0):
        return None
    rating = f"{c.rating:.1f}" if c.rating is not None else "-"
    return f"{c.country or '?'}|{spent_bucket(c.total_spent)}|{rating}|{c.total_reviews or 0}"


def title_tokens(title: str) -> list[str]:
    return sorted({w for w in _WORD.findall(title.lower()) if len(w) >= 3 and w not in _STOP})


def similarity(a: list[str], b: list[str]) -> float:
    sa, sb = set(a), set(b)
    return len(sa & sb) / len(sa | sb) if sa and sb else 0.0


def detect(job: Job, registry: dict[str, list[dict]], now: datetime | None = None) -> list[str]:
    """Earlier job ids (other than this one, seen in the last WINDOW_DAYS) that this posting
    looks like a repost of."""
    key = client_key(job)
    if not key:
        return []
    toks = title_tokens(job.title)
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=WINDOW_DAYS)).isoformat()
    return [e["job"] for e in registry.get(key, [])
            if e["job"] != job.id and e.get("seen", "") >= since and similarity(toks, e["title"]) >= SIMILARITY]


ALERTED = {"announced", "published", "review_alerted", "drafted"}


def dedupe(scored: list, st, block) -> list[str]:
    """No redundant alerts: a repost of a job we already alerted, or a near-duplicate of a better job in
    this same run, is not alerted again (it is not penalised either: it just does not reach Slack).
    ``block(sj, reason)`` demotes a job (quota._block)."""
    notes: list[str] = []
    kept: list = []
    for sj in sorted(scored, key=lambda s: -s.score):
        alertable = sj.passes or (sj.policy is not None and sj.policy.verdict == "review")
        if not alertable or st.is_seen(sj.job.id):
            continue
        prior = [p for p in sj.reposted_from
                 if (st.seen.get(p) or {}).get("stage") in ALERTED or (st.seen.get(p) or {}).get("notified")]
        if prior:
            block(sj, f"republicación de {prior[0]}, ya avisada: sin alerta nueva")
            notes.append(f"{sj.job.id}: repost de {prior[0]} ya avisado")
            continue
        key, toks = client_key(sj.job), title_tokens(sj.job.title)
        twin = next((k for k in kept if key and client_key(k.job) == key
                     and similarity(toks, title_tokens(k.job.title)) >= SIMILARITY), None)
        if twin is not None:
            block(sj, f"casi igual a {twin.job.id} en esta corrida: sin alerta duplicada")
            notes.append(f"{sj.job.id}: duplicado de {twin.job.id}")
            continue
        kept.append(sj)
    return notes


def register(registry: dict[str, list[dict]], job: Job, run: str, now: datetime | None = None) -> None:
    key = client_key(job)
    if not key:
        return
    entries = registry.setdefault(key, [])
    if any(e["job"] == job.id for e in entries):
        return
    entries.append({"job": job.id, "title": title_tokens(job.title), "run": run,
                    "seen": (now or datetime.now(timezone.utc)).isoformat()})
    del entries[:-PER_KEY]


def prune(registry: dict[str, list[dict]], now: datetime | None = None) -> None:
    limit = ((now or datetime.now(timezone.utc)) - timedelta(days=KEEP_DAYS)).isoformat()
    for key in list(registry):
        registry[key] = [e for e in registry[key] if e.get("seen", "") >= limit]
        if not registry[key]:
            del registry[key]
