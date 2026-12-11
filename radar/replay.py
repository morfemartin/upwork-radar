"""Historical replay: re-score stored runs with the clock frozen at each run's own time.

A run directory is named after its UTC start (``20261205T135524Z``). Replaying with
``now`` taken from that name makes age-dependent rules (max age, freshness) behave as
they did when the run happened, so two engine versions can be compared job by job.

The replay never reads or writes the seen-state: it scores every job of every run, so
the comparison covers jobs that the live pipeline would have skipped as already seen.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .config import Config
from .models import Job, ScoredJob
from . import reposts as repostmod
from .score import score_all

RUN_FORMAT = "%Y%m%dT%H%M%SZ"


def run_time(run_dir: str | Path) -> datetime | None:
    """UTC start time encoded in a run directory name, or None for ad-hoc runs."""
    try:
        return datetime.strptime(Path(run_dir).name[:16], RUN_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def iter_runs(inbox: str | Path) -> Iterable[Path]:
    for d in sorted(Path(inbox).iterdir()):
        if d.is_dir() and (d / "jobs.json").exists() and run_time(d):
            yield d


def decision(s: ScoredJob) -> dict:
    """The compact, comparable outcome of scoring one job."""
    return {
        "passes": s.passes,
        "score": round(s.score, 1),
        "knockouts": sorted(s.knockouts),
        "lane": s.primary_lane,
        "identity": s.identity,
        "assignee": s.assignee,
    }


def replay_run(run_dir: Path, cfg: Config, history: dict | None = None) -> dict[str, dict]:
    jobs = [Job(**j) for j in json.loads((run_dir / "jobs.json").read_text(encoding="utf-8"))]
    now = run_time(run_dir)
    scored = score_all(jobs, cfg, now=now, history=history)
    if history is not None:                 # runs are replayed in time order: earlier postings are known
        for j in jobs:
            repostmod.register(history, j, run=run_dir.name, now=now)
    return {s.job.id: decision(s) for s in scored}


def replay(inbox: str | Path, cfg: Config) -> dict[str, dict[str, dict]]:
    """run name -> job id -> decision. The cross-run repost registry is rebuilt as the runs replay."""
    history: dict = {}
    return {d.name: replay_run(d, cfg, history) for d in iter_runs(inbox)}


def diff(a: dict[str, dict[str, dict]], b: dict[str, dict[str, dict]],
         fields: tuple[str, ...] = ("passes", "score", "knockouts", "lane", "identity", "assignee")) -> list[dict]:
    """Every (run, job, field) where two replays disagree."""
    out = []
    for run in sorted(set(a) | set(b)):
        ra, rb = a.get(run, {}), b.get(run, {})
        for jid in sorted(set(ra) | set(rb)):
            da, db = ra.get(jid), rb.get(jid)
            if da is None or db is None:
                out.append({"run": run, "job": jid, "field": "_presence", "a": da is not None, "b": db is not None})
                continue
            for f in fields:
                if da.get(f) != db.get(f):
                    out.append({"run": run, "job": jid, "field": f, "a": da.get(f), "b": db.get(f)})
    return out


def summary(result: dict[str, dict[str, dict]]) -> dict:
    evals = sum(len(r) for r in result.values())
    passing = {jid for r in result.values() for jid, d in r.items() if d["passes"]}
    return {
        "runs": len(result),
        "evaluations": evals,
        "unique_jobs": len({jid for r in result.values() for jid in r}),
        "unique_passing": len(passing),
        "digest": digest(result),
    }


def digest(result: dict) -> str:
    return hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()[:16]


def stored_vs_replay(inbox: str | Path, cfg: Config) -> dict:
    """How far today's engine+config drift from what each run actually decided."""
    agree = disagree = 0
    flips: list[dict] = []
    for d in iter_runs(inbox):
        if not (d / "scored.json").exists():
            continue
        stored = {s["job"]["id"]: s["passes"] for s in json.loads((d / "scored.json").read_text(encoding="utf-8"))}
        now = replay_run(d, cfg)
        for jid, passed in stored.items():
            if jid not in now:
                continue
            if now[jid]["passes"] == passed:
                agree += 1
            else:
                disagree += 1
                flips.append({"run": d.name, "job": jid, "stored": passed, "replay": now[jid]["passes"]})
    return {"agree": agree, "disagree": disagree, "flips": flips}
