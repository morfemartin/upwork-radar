"""Real alert quotas, independent of how many times the radar runs.

Two caps, both counted from what actually went out to Slack (the ledger in the state file),
never from what one run happened to see:

* daily cap per exploratory lane: ``max_alerts_per_day`` of the exploratory positioning line
  that owns the lane (knowledge/profiles/<person>.yaml). Strategic-expansion work never crowds
  the core pipeline, however often the radar runs in a day.
* monthly cap per lane: ``monthly_cap`` of the lane policy, usually set by a strategy overlay
  (config/strategy/embroidery.yaml option b). Applies with or without policy verdicts.

``apply`` runs at score time (it only demotes jobs that would exceed a cap) and ``record`` runs
at notify time, after a message is really sent. Days and months are UTC.
"""

from __future__ import annotations

from datetime import datetime, timezone

from . import capability as capmod
from .config import Config
from .models import ScoredJob
from .state import State

LEDGER_DAYS = 70          # enough history for the current and the previous month


def _day(now: datetime | None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date().isoformat()


def exploratory_limits(cfg: Config) -> dict[str, int]:
    """lane -> alerts per day, from every exploratory positioning line (the strictest wins)."""
    ctxs = capmod.load_contexts(cfg)
    limits: dict[str, int] = {}
    for c in (ctxs.profiles.values() if ctxs else []):
        for line in c.positioning:
            if line.exploratory and line.max_alerts_per_day is not None:
                for lane in line.lanes:
                    limits[lane] = min(limits.get(lane, line.max_alerts_per_day), line.max_alerts_per_day)
    return limits


def used(st: State, lane: str | None, *, day: str | None = None, month: str | None = None,
         mode: str | None = None, kind: str | None = None) -> int:
    """Alerts charged to the ledger; ``lane=None`` counts every lane."""
    n = 0
    for d, entries in st.alerts.items():
        if day and d != day:
            continue
        if month and not d.startswith(month):
            continue
        n += sum(1 for e in entries if (lane is None or e.get("lane") == lane)
                 and (mode is None or e.get("mode") == mode) and (kind is None or e.get("kind") == kind))
    return n


def _is_exploratory(sj: ScoredJob, cfg: Config) -> bool:
    if sj.policy is not None:
        return sj.policy.lane_mode == "exploratory"
    lane = sj.primary_lane
    return bool(lane and lane in cfg.lanes.lanes and cfg.lanes.lanes[lane].exploratory)


def _alertable(sj: ScoredJob) -> bool:
    """Would this job produce a Slack alert? passes -> brief; review verdict -> review alert."""
    return sj.passes or (sj.policy is not None and sj.policy.verdict == "review")


def _block(sj: ScoredJob, reason: str) -> None:
    sj.passes = False
    if sj.policy is not None:
        sj.policy.verdict = "reject"
        sj.policy.reasons.append(f"reject: {reason}")
    if reason not in sj.knockouts:
        sj.knockouts.append(reason)


def apply(scored: list[ScoredJob], st: State, cfg: Config, now: datetime | None = None) -> list[str]:
    """Demote, best first (rank_key), every alert that would exceed a daily or monthly cap."""
    day = _day(now)
    month = day[:7]
    daily = exploratory_limits(cfg)
    taken_day: dict[str, int] = {}
    taken_month: dict[str, int] = {}
    review_left = cfg.weights.max_review_per_day - used(st, None, day=day, kind="review")
    notes: list[str] = []
    from .score import rank_key
    for sj in sorted(scored, key=lambda s: -rank_key(s, cfg)):
        lane = sj.primary_lane
        if not lane or not _alertable(sj) or st.is_seen(sj.job.id):
            continue
        if _is_exploratory(sj, cfg) and lane in daily:
            n = used(st, lane, day=day, mode="exploratory") + taken_day.get(lane, 0)
            if n >= daily[lane]:
                _block(sj, f"tope diario exploratorio de {lane} alcanzado ({daily[lane]}/día)")
                notes.append(f"{sj.job.id}: tope diario {lane}")
                continue
            taken_day[lane] = taken_day.get(lane, 0) + 1
        cap = cfg.policy.for_lane(lane).monthly_cap
        if cap is not None:
            n = used(st, lane, month=month) + taken_month.get(lane, 0)
            if n >= cap:
                _block(sj, f"tope mensual de {lane} alcanzado ({cap}/mes)")
                notes.append(f"{sj.job.id}: tope mensual {lane}")
                continue
            taken_month[lane] = taken_month.get(lane, 0) + 1
        if not sj.passes and sj.policy is not None and sj.policy.verdict == "review":
            if review_left <= 0:
                _block(sj, f"tope diario de revisiones alcanzado ({cfg.weights.max_review_per_day}/día)")
                notes.append(f"{sj.job.id}: tope diario de revisiones")
                continue
            review_left -= 1
    return notes


def record(st: State, sj: ScoredJob, cfg: Config, kind: str, now: datetime | None = None) -> None:
    """Charge one alert to the ledger. notify calls it after every post attempt, also an uncertain
    one (it may have reached Slack): a cap is never exceeded because of a timeout."""
    day = _day(now)
    st.alerts.setdefault(day, []).append({
        "job": sj.job.id, "lane": sj.primary_lane, "kind": kind,
        "mode": "exploratory" if _is_exploratory(sj, cfg) else "core",
    })
    keep = sorted(st.alerts)[-LEDGER_DAYS:]
    st.alerts = {k: st.alerts[k] for k in keep}
