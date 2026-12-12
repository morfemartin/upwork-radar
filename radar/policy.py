"""Policy verdicts: pass / review / reject / unknown, each with reasons and policy_version.

Floors (budget, hourly rate) protect us from underpriced work; they do not rank.
Ranking comes from the score (fit, competitive advantage, commercial potential).
Exploratory (strategic-expansion) lanes can never pass: at most review.
"""

from __future__ import annotations

import re

from .config import Config
from .contracts import PolicyDecision
from .models import ScoredJob

ORDER = {"pass": 0, "unknown": 1, "review": 2, "reject": 3}


def _worse(a: str, b: str) -> str:
    return a if ORDER[a] >= ORDER[b] else b


def decide(sj: ScoredJob, cfg: Config, fit: float | None, exploratory: bool) -> PolicyDecision:
    p = cfg.policy
    lane = sj.primary_lane
    lp = p.for_lane(lane, sj.assignee)
    j, c = sj.job, sj.job.client
    verdict, reasons = "pass", []

    def hit(v: str, why: str) -> None:
        nonlocal verdict
        verdict = _worse(verdict, v)
        reasons.append(f"{v}: {why}")

    for k in sj.knockouts:                         # legacy knockouts stay hard rejects
        hit("reject", k)
    if lp.disabled:
        hit("reject", f"arista {lane} desactivada por la estrategia vigente")

    # --- commercial protection: floors
    if j.budget_fixed and j.budget_fixed > 1:
        if lp.min_fixed and j.budget_fixed < lp.min_fixed:
            hit("reject", f"fijo ${j.budget_fixed:,.0f} < mínimo ${lp.min_fixed:,.0f} ({lane})")
        elif lp.review_fixed and j.budget_fixed < lp.review_fixed:
            hit("review", f"fijo ${j.budget_fixed:,.0f} bajo ${lp.review_fixed:,.0f}: proponer fases")
    elif j.rate_min or j.rate_max:
        top = j.rate_max or j.rate_min
        if lp.min_rate and top < lp.min_rate:
            hit("reject", f"tarifa ${top:g}/h < mínimo ${lp.min_rate:g}/h ({lane})")
        elif lp.review_rate and top < lp.review_rate:
            hit("review", f"tarifa ${top:g}/h bajo ${lp.review_rate:g}/h")
    elif lp.min_fixed or lp.min_rate:
        hit("unknown", "presupuesto no indicado")

    # --- positioning fit required by the profile's policy (e.g. specialised video editing)
    if lp.min_fit is not None and fit is not None and fit < lp.min_fit:
        hit("review", f"encaje con el posicionamiento {fit:.2f} < {lp.min_fit:g} ({lane})")

    # --- competition, with exceptional-fit override
    n = proposals_estimate(j)
    if n is not None:
        if lp.max_proposals and n > lp.max_proposals:
            if fit is not None and fit >= p.exceptional_fit:
                hit("review", f"{n} propuestas, pero encaje excepcional ({fit:.2f})")
            else:
                hit("reject", f"{n} propuestas > {lp.max_proposals}")
        elif lp.review_proposals and n > lp.review_proposals:
            hit("review", f"{n} propuestas")

    # --- client
    if c.rating is not None and (c.total_reviews or 0) >= p.client_min_reviews:
        if c.rating < p.client_min_rating:
            hit("reject", f"rating del cliente {c.rating:g}")
        elif c.rating < p.client_review_rating:
            hit("review", f"rating del cliente {c.rating:g}")
    if sj.risk is not None:
        if sj.risk > p.max_risk:
            hit("reject", f"riesgo de cliente {sj.risk:.2f}")
        elif sj.risk > p.review_risk:
            hit("review", f"riesgo de cliente {sj.risk:.2f}")
    if not j.has_details and cfg.weights.require_details:
        hit("unknown", "falta el detalle del cliente (`get`)")

    # --- score
    w = cfg.weights
    if sj.score < w.notify_threshold - w.shortlist_margin:
        hit("reject", f"score {sj.score:.0f} < {w.notify_threshold - w.shortlist_margin:g}")
    elif sj.score < w.notify_threshold:
        hit("review", f"score {sj.score:.0f} bajo el umbral {w.notify_threshold:g}")

    # --- exploratory lanes never pass
    if exploratory and verdict == "pass":
        verdict = "review"
        reasons.append("review: carril exploratorio (nunca pasa directo)")

    mode = "exploratory" if exploratory else ("core" if fit is not None else "legacy")
    return PolicyDecision(verdict=verdict, reasons=reasons or ["pass: cumple la política"],
                          policy_version=p.version, lane_mode=mode)


_TIER = re.compile(r"(\d+)\s*(?:to|-|–)\s*(\d+)")


def proposals_estimate(job) -> float | None:
    """Exact count when the plan shows it, else the middle of Upwork's tier ("10 to 15" -> 12.5)."""
    a = job.activity
    if a.proposals is not None:
        return a.proposals
    t = (a.proposals_tier or "").lower()
    if not t:
        return None
    m = _TIER.search(t)
    if m:
        return (int(m.group(1)) + int(m.group(2))) / 2
    nums = [int(x) for x in re.findall(r"\d+", t)]
    if not nums:
        return None
    if "less" in t or "fewer" in t:
        return nums[0] / 2
    return float(nums[0])                           # "50+"


def profile_floor_knockouts(sj: ScoredJob, cfg: Config) -> list[str]:
    """Hard floors from the assigned person's own policy (fixed budget, hourly rate). They act in
    every mode, like the lane floors in filters; competition and fit act only in verdicts."""
    own = cfg.policy.person_lane(sj.primary_lane, sj.assignee)
    if own is None:
        return []
    j, lane, who = sj.job, sj.primary_lane, sj.assignee
    out = []
    if own.min_fixed and j.budget_fixed and 1 < j.budget_fixed < own.min_fixed:
        out.append(f"presupuesto ${j.budget_fixed:,.0f} bajo el mínimo acordado de {who} para {lane} "
                   f"(${own.min_fixed:,.0f})")
    top = j.rate_max or j.rate_min
    if j.budget_fixed is None and top and own.min_rate and top < own.min_rate:
        out.append(f"tarifa ${top:g}/h bajo el mínimo acordado de {who} para {lane} (${own.min_rate:g}/h)")
    return out


def cap_exploratory(scored: list[ScoredJob], limit: int | None) -> None:
    """Keep at most ``limit`` exploratory reviews per batch (best score first); the rest are rejected."""
    if limit is None:
        return
    kept = 0
    for s in sorted(scored, key=lambda s: -s.score):
        if s.policy and s.policy.lane_mode == "exploratory" and s.policy.verdict == "review":
            kept += 1
            if kept > limit:
                s.policy.verdict = "reject"
                s.policy.reasons.append(f"reject: cupo exploratorio de {limit} por corrida agotado")
