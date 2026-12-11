"""Company & Client Intelligence: Client Risk Index, repost fingerprint, brief summary.

The risk index is a 0-1 heuristic (higher = riskier). Each component carries a short
Spanish reason so the brief and the policy can explain the number. It is a review
aid, not a verdict on any person: it only uses what Upwork shows about the client
account (payment, record, reviews freelancers left).
"""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Iterable

from .models import Job

RED_FLAGS = ("unresponsive", "scam", "didn't pay", "did not pay", "never paid", "refund", "disappeared",
             "rude", "unfair", "micromanag", "scope creep", "unpaid", "not pay", "ghosted")


def spent_bucket(spent: float | None) -> str:
    s = spent or 0
    if s <= 0:
        return "0"
    if s < 1_000:
        return "<1k"
    if s < 10_000:
        return "1k-10k"
    if s < 100_000:
        return "10k-100k"
    return "100k+"


def fingerprint(job: Job) -> str:
    """Stable-ish client identity across postings (Upwork hides the client id in search)."""
    c = job.client
    rating = f"{c.rating:.1f}" if c.rating is not None else "-"
    return f"{c.country or '?'}|{spent_bucket(c.total_spent)}|{c.jobs_posted if c.jobs_posted is not None else '-'}|{rating}"


def repost_index(jobs: Iterable[Job]) -> dict[str, set[str]]:
    """fingerprint -> ids of jobs in this batch that repeat another one from the same client
    (similar title). Different jobs from one client are not reposts. Only fingerprints with a
    record are meaningful (new accounts collide)."""
    from .reposts import SIMILARITY, similarity, title_tokens
    groups: dict[str, list[Job]] = defaultdict(list)
    for j in jobs:
        if (j.client.jobs_posted or 0) >= 2 or (j.client.total_spent or 0) > 0:
            groups[fingerprint(j)].append(j)
    idx: dict[str, set[str]] = defaultdict(set)
    for fp, js in groups.items():
        toks = {j.id: title_tokens(j.title) for j in js}
        for a in js:
            for b in js:
                if a.id != b.id and similarity(toks[a.id], toks[b.id]) >= SIMILARITY:
                    idx[fp].update((a.id, b.id))
    return idx


GOOD_HIRER = 50          # hire rate (%) from which a repost is not penalised


def risk_index(job: Job, repost_count: int = 0, reposted_from: list[str] | None = None) -> tuple[float, list[str]]:
    c = job.client
    r, why = 0.0, []
    if c.payment_verified is False:
        r += 0.35
        why.append("pago no verificado")
    elif c.payment_verified is None:
        r += 0.1
        why.append("verificación de pago desconocida")
    if c.rating is not None and (c.total_reviews or 0) >= 1:
        if c.rating < 3.5:
            r += 0.3
            why.append(f"rating {c.rating:g} con {c.total_reviews} reseña(s)")
        elif c.rating < 4.5:
            r += 0.12
            why.append(f"rating {c.rating:g}")
    if c.hire_rate is not None and (c.jobs_posted or 0) >= 3:
        if c.hire_rate == 0:
            r += 0.3
            why.append(f"hire rate 0% en {c.jobs_posted} jobs")
        elif c.hire_rate < 30:
            r += 0.15
            why.append(f"hire rate {c.hire_rate:g}%")
    if not (c.total_spent or 0) and (c.jobs_posted or 0) <= 1:
        r += 0.1
        why.append("cuenta nueva sin gasto")
    text = " ".join(c.feedback).lower()
    flags = [f for f in RED_FLAGS if f in text]
    if flags:
        r += min(0.3, 0.1 * len(flags))
        why.append("reseñas con alertas: " + ", ".join(flags[:3]))
    evidence = len(reposted_from or []) or max(0, repost_count - 1)
    if evidence:
        # a repost is a risk signal only when the client does not usually hire: a client who hires most
        # of what it posts may simply be posting similar work again
        if c.hire_rate is not None and c.hire_rate >= GOOD_HIRER:
            why.append(f"posible republicación ({evidence}); sin penalización: contrata el {c.hire_rate:g}% de sus jobs")
        elif reposted_from:
            r += 0.15
            why.append(f"republicación de {len(reposted_from)} job(s) anterior(es)")
        else:
            r += 0.1
            why.append(f"publicó {repost_count} jobs casi iguales en esta corrida (posible repost)")
    return round(min(1.0, r), 3), why


def repeat_potential(job: Job) -> float:
    """How likely a good first job becomes recurring revenue (0-1)."""
    c = job.client
    spend = min(1.0, math.log10((c.total_spent or 0) + 1) / 5)
    hires = min(1.0, (c.hires or 0) / 10)
    rate = (c.hire_rate or 0) / 100 if c.hire_rate is not None else 0.3
    return round(0.5 * spend + 0.25 * hires + 0.25 * rate, 3)


def client_intel(job: Job, risk: float, reasons: list[str], fp: str, repost_count: int) -> dict:
    c = job.client
    return {
        "fingerprint": fp,
        "risk": risk,
        "risk_reasons": reasons,
        "repeat_potential": repeat_potential(job),
        "spent_bucket": spent_bucket(c.total_spent),
        "similar_postings": repost_count,
        "review_count": c.total_reviews,
        "feedback_samples": len(c.feedback),
    }
