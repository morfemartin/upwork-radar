"""Factor scoring and probability estimate.

score_base = 100 * sum(w_i * f_i) / sum(w_i)            (every f_i in 0..1)
P(hire)    = sigmoid(bias + slope * score/100)           (heuristic until calibrated)
EV         = P * expected_pay - connects_cost * connect_value

Identity routing (route.py) then scales the score by how credible each sending
identity is in the job's lane.
"""

from __future__ import annotations

import math
import re
from datetime import datetime

from . import capability as capmod
from .clients import client_intel, fingerprint, repeat_potential, repost_index, risk_index
from .config import Config
from .filters import age_hours, knockouts
from .lanes import classify, flags, matched
from .models import Factor, Job, LaneHit, ScoredJob
from . import reposts as repostmod
from .policy import cap_exploratory, decide, profile_floor_knockouts
from .route import route

V2_WEIGHTS = {"capability_fit": 1.6, "commercial_potential": 1.2, "client_risk": 1.0}

_LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+\S", re.MULTILINE)


def sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def proposals_value(job: Job, cfg: Config) -> tuple[float, str]:
    n = job.activity.proposals
    if n is None and job.activity.proposals_tier:
        tier = job.activity.proposals_tier.lower()
        n = {"fewer than 5": 2, "5 to 10": 7, "10 to 15": 12, "15 to 20": 17, "20 to 50": 35, "50+": 60}.get(tier)
    if n is None:
        return 0.5, "propuestas desconocidas"
    for b in cfg.weights.competition_buckets:
        if b.max is None or n < b.max:
            return b.value, f"{n} propuestas"
    return 0.0, f"{n} propuestas"


def f_client(job: Job, cfg: Config) -> tuple[float, str]:
    c = job.client
    tier = cfg.countries.tier(c.country)
    country = cfg.countries.value(c.country)
    parts = [cfg.weights.country_weight * country]
    parts.append(0.15 if c.payment_verified else 0.0)
    parts.append(0.20 * (min(c.hire_rate, 100) / 100 if c.hire_rate is not None else 0.4))
    spent = c.total_spent or 0
    parts.append(0.15 * min(1.0, math.log10(spent + 1) / 5))          # $100k -> 1.0
    if c.rating is not None and (c.total_reviews or 0) > 0:
        parts.append(0.10 * max(0.0, min(1.0, (c.rating - 4.0))))
        parts.append(0.05)
    label = f"tier {tier}" if not cfg.countries.values else f"país {country:.2f}"
    note = f"{c.country or '?'} ({label}), gasto ${spent:,.0f}, hire rate {c.hire_rate if c.hire_rate is not None else '?'}%"
    return round(min(1.0, sum(parts)), 3), note


def f_competition(job: Job, cfg: Config, now: datetime | None) -> tuple[float, str]:
    v, note = proposals_value(job, cfg)
    if not (cfg.weights.engagement and cfg.weights.engagement.interview_points):
        v -= min(0.3, 0.1 * job.activity.invited_to_interview)   # 2.1.0; with engagement, see engagement()
    age = age_hours(job, now)
    if age is not None:
        if age < 6:
            v += 0.1
        elif age > 48:
            v -= 0.2
        note += f", {age:.0f} h de publicado"
    return max(0.0, min(1.0, v)), note


def best_analog(job: Job, lanes: list[LaneHit], cfg: Config,
                identity: str | None = None) -> tuple[float, str | None]:
    """Portfolio alignment: overlap between a piece's lanes/tags and the job text.

    With `identity`, only pieces that identity may cite are considered.
    """
    text = job.text.lower()
    lane_strength = {h.lane: h.strength for h in lanes}
    best, best_id = 0.0, None
    for item in cfg.portfolio.items:
        if identity and item.identities and identity not in item.identities:
            continue
        lane_part = max((lane_strength.get(l, 0.0) for l in item.lanes), default=0.0)
        tag_hits = len(matched(item.tags, text))
        tag_part = min(1.0, tag_hits / 3)
        v = 0.5 * lane_part + 0.5 * tag_part
        if not item.uploaded:
            v *= cfg.portfolio.not_uploaded_factor
        if v > best:
            best, best_id = v, item.id
    tv, _ = track_match(job, lanes, cfg, identity)
    return round(max(best, tv), 3), best_id


def track_match(job: Job, lanes: list[LaneHit], cfg: Config,
                identity: str | None = None) -> tuple[float, str | None]:
    """Affinity with work we actually delivered (track_record.yaml): same line, similar project tags,
    a client from the same industry or country. Feeds portfolio_fit; the citable analog stays a
    portfolio piece."""
    tr = cfg.track_record
    if not tr.items:
        return 0.0, None
    text = job.text.lower()
    lane_strength = {h.lane: h.strength for h in lanes}
    country = cfg.countries.normalize(job.client.country)
    best, best_id = 0.0, None
    for t in tr.items:
        if identity and t.identities and identity not in t.identities:
            continue
        lane_part = max((lane_strength.get(l, 0.0) for l in t.lanes), default=0.0)
        if lane_part == 0:
            continue                     # a past client only counts for work in the same line
        v = 0.5 * lane_part + 0.5 * min(1.0, len(matched(t.tags, text)) / 3)
        v *= tr.outcome_factor.get(t.outcome, 0.7)
        if t.industry and matched(t.industry, text):
            v += tr.industry_bonus       # a client like one we already served
        if t.country and country and cfg.countries.normalize(t.country) == country:
            v += tr.country_bonus
        v = min(1.0, v)
        if v > best:
            best, best_id = v, t.id
    return round(best, 3), best_id


def answered_invites(job: Job, cfg: Config) -> tuple[float, bool]:
    """(invites a freelancer answered, whether that count is known). Upwork often hides unanswered invites:
    then a configured share of the invites sent is taken as answered."""
    a = job.activity
    if a.unanswered_invites is not None:
        return float(max(0, a.invites_sent - a.unanswered_invites)), True
    e = cfg.weights.engagement
    return a.invites_sent * (e.unknown_answer_rate if e else 0.5), False


def _in_home(job: Job, cfg: Config) -> bool:
    e = cfg.weights.engagement
    home = {cfg.countries.normalize(c) for c in (e.home_countries if e else [])}
    return any(cfg.countries.normalize(c) in home for c in job.preferred_countries)


def engagement(job: Job, cfg: Config) -> tuple[float, list[str], list[str]]:
    """(points off, warnings, knockouts) from who the client already talks to and where it wants its
    freelancer. Without ``weights.engagement`` nothing changes (2.1.0)."""
    e = cfg.weights.engagement
    if e is None:
        return 0.0, [], []
    pts, warn, ko = 0.0, [], []
    n = job.activity.invited_to_interview
    if n and e.interview_points:
        p = min(e.interview_max_points or float("inf"), e.interview_points * n)
        pts += p
        warn.append(f"ya entrevista a {n} (−{p:g} pts)")
    sent = job.activity.invites_sent
    if sent and e.invite_points:
        answered, known = answered_invites(job, cfg)
        p = round(min(e.invite_max_points or float("inf"), e.invite_points * answered), 1)
        pts += p
        how = (f"respondieron {answered:g}" if known
               else f"Upwork no dice cuántas respondieron; se asume {e.unknown_answer_rate:.0%}")
        warn.append(f"invitó a {sent} freelancers ({how}, −{p:g} pts)")
    if job.preferred_countries and e.home_countries and not _in_home(job, cfg):
        where = ", ".join(job.preferred_countries[:3])
        if job.location_required:
            ko.append(f"solo acepta freelancers de {where}")
        elif e.preferred_elsewhere_points:
            pts += e.preferred_elsewhere_points
            warn.append(f"prefiere freelancers de {where} (−{e.preferred_elsewhere_points:g} pts)")
    return pts, warn, ko


def f_combo(lanes: list[LaneHit]) -> tuple[float, str]:
    n = len(lanes)
    v = {0: 0.0, 1: 0.4, 2: 0.8}.get(n, 1.0)
    return v, f"{n} arista(s): {', '.join(h.lane for h in lanes)}" if lanes else "ninguna arista"


def upside(job: Job, cfg: Config) -> tuple[float, list[str]]:
    """Multiplier on the posted pay for engagements likely to grow (ongoing work, long fixed projects,
    clients who spend a lot), capped. 1.0 when weights.upside is not configured."""
    u = cfg.weights.upside
    if u is None:
        return 1.0, []
    mult, why = 1.0, []
    terms = matched(u.terms, job.text.lower())
    if terms:
        mult *= u.terms_multiplier
        why.append(terms[0])
    if job.job_type == "fixed" and (job.duration or "") in u.long_durations:
        mult *= u.long_multiplier
        why.append(job.duration)
    if (job.client.total_spent or 0) >= u.big_spender_usd:
        mult *= u.big_spender_multiplier
        why.append(f"cliente gastó ${job.client.total_spent:,.0f}")
    return min(u.cap, mult), why


def expected_pay(job: Job, cfg: Config) -> float | None:
    if job.budget_fixed and job.budget_fixed > 1:
        base = job.budget_fixed
    elif job.rate_max or job.rate_min:
        rate = job.rate_max or job.rate_min
        hours = cfg.weights.duration_hours.get(job.duration or "", cfg.weights.duration_hours.get("default", 30))
        base = rate * hours
    else:
        return None
    return base * upside(job, cfg)[0]


def f_pay_size(job: Job, cfg: Config) -> tuple[float, str, float | None]:
    pay = expected_pay(job, cfg)
    if pay is None:
        return 0.3, "presupuesto no indicado", None
    ref = cfg.weights.pay_reference
    v = max(0.0, min(1.0, math.log10(max(pay, 1)) / math.log10(ref)))
    mult, why = upside(job, cfg)
    note = f"pago esperado ~${pay:,.0f}"
    if mult > 1:
        note += f" (potencial ×{mult:.1f}: {', '.join(why)})"
    return round(v, 3), note, pay


def is_new_client(job: Job) -> bool:
    return not job.client.jobs_posted or job.client.jobs_posted <= 1


def rank_key(sj: ScoredJob, cfg: Config) -> float:
    """Sort value, larger first. With rank_by=expected_value: P(hire) x pay - Connects; jobs with no
    stated pay are valued at the lane's typical pay (weights.pay_reference / 3) so they are not buried."""
    if cfg.weights.rank_by != "expected_value":
        return sj.score
    if sj.expected_value is not None:
        return sj.expected_value
    return (sj.probability or 0) * cfg.weights.pay_reference / 3


def f_pay_speed(job: Job, cfg: Config) -> tuple[float, str]:
    v, notes = 0.2, []
    if job.job_type == "fixed":
        v += 0.3
        notes.append("precio fijo")
    if (job.duration or "").lower().startswith("less than 1 month"):
        v += 0.3
        notes.append("< 1 mes")
    if len(_LIST_ITEM.findall(job.description)) >= 3:
        v += 0.2
        notes.append("entregables claros")
    if matched(cfg.lanes.deferred_start, job.description.lower()):
        v = 0.0
        notes.append("arranque diferido")
    return max(0.0, min(1.0, v)), ", ".join(notes) or "sin señales de cobro rápido"


def f_specificity(job: Job) -> tuple[float, str]:
    n = len(job.description)
    items = len(_LIST_ITEM.findall(job.description))
    v = min(1.0, n / 1500) * 0.7 + min(1.0, items / 5) * 0.3
    return round(v, 3), f"{n} caracteres, {items} ítems"


def decide_mode(job: Job, lanes: list[LaneHit], cfg: Config) -> str:
    text = job.text.lower()
    if len(job.description) >= cfg.weights.full_mode_min_chars:
        return "full"
    if len(lanes) >= 2 or matched(cfg.lanes.full_mode_terms, text):
        return "full"
    return "fast"


def suggest_hook(flag_list: list[str], lanes: list[LaneHit], analog_fit: float) -> str:
    if "H5" in flag_list:
        return "C"                       # emotional mirror
    if analog_fit >= 0.75:
        return "D"                       # image / curiosity on a strong analog
    lane = lanes[0].lane if lanes else ""
    if lane in ("branding", "web"):
        return "A"                       # conceptual statement
    if lane in ("motion_ui", "techpack"):
        return "B"                       # reframe the problem
    return "E"


def portfolio_matches(job: Job, lanes: list[LaneHit], cfg: Config, identity: str | None,
                      ctxs, limit: int = 3) -> list[dict]:
    """Top portfolio pieces the sending identity may cite, uploaded ones first."""
    text = job.text.lower()
    lane_strength = {h.lane: h.strength for h in lanes}
    out = []
    for item in cfg.portfolio.items:
        if identity and item.identities and identity not in item.identities:
            continue
        lane_part = max((lane_strength.get(l, 0.0) for l in item.lanes), default=0.0)
        tags = matched(item.tags, text)
        v = 0.5 * lane_part + 0.5 * min(1.0, len(tags) / 3)
        if not item.uploaded:
            v *= cfg.portfolio.not_uploaded_factor
        if v > 0:
            level = capmod.evidence_level_of_item(item.id, ctxs)
            out.append({"id": item.id, "name": item.name, "fit": round(v, 3), "uploaded": item.uploaded,
                        "level": level, "level_es": capmod.LEVEL_ES[level], "tags": tags[:4]})
    out.sort(key=lambda m: (not m["uploaded"], -m["fit"]))
    return out[:limit]


def commercial_potential(job: Job, lanes: list[LaneHit], cfg: Config, team_fit: dict | None,
                         line_weight: float) -> tuple[float, str]:
    """Value beyond the budget: size, repeat potential, expansion, strategic weight, proof."""
    _, _, pay = f_pay_size(job, cfg)
    size = 0.3 if pay is None else max(0.0, min(1.0, math.log10(max(pay, 1)) / math.log10(cfg.weights.pay_reference)))
    repeat = repeat_potential(job)
    expansion = {0: 0.0, 1: 0.3}.get(len(lanes), 1.0)
    proof = 0.0
    if team_fit:
        proof = {"validated": 1.0, "demonstrated": 0.75, "strategic": 0.4}.get(team_fit.get("level"), 0.0)
    v = 0.35 * size + 0.2 * repeat + 0.15 * expansion + 0.15 * line_weight + 0.15 * proof
    note = (f"tamaño {size:.2f}, recompra {repeat:.2f}, ampliación {expansion:.2f}, "
            f"línea {line_weight:.2f}, prueba {proof:.2f}")
    return round(v, 3), note


def _line_weight(lanes: list[LaneHit], ctxs) -> tuple[float, bool]:
    """Strategic weight of the job's primary lane across the team, and whether it is exploratory."""
    if not lanes or not ctxs:
        return 0.0, False
    best, exploratory = 0.0, False
    for c in ctxs.profiles.values():
        line = c.lane_line(lanes[0].lane)
        if line:
            w = line.weight * (1.0 if line.kind == "core" else 0.6)
            if w > best:
                best = w
            exploratory = exploratory or line.exploratory
    return round(best, 3), exploratory


def score_job(job: Job, cfg: Config, now: datetime | None = None,
              reposts: dict[str, set[str]] | None = None,
              history: dict | None = None) -> ScoredJob:
    lanes = classify(job, cfg.lanes)
    ko, warn = knockouts(job, lanes, cfg, now)
    fl = flags(job, cfg.lanes)
    w = cfg.weights.weights
    feat = cfg.features
    ctxs = capmod.load_contexts(cfg)

    fit, analog_id = best_analog(job, lanes, cfg)
    track_v, track_id = track_match(job, lanes, cfg)
    if job.activity.proposals is not None and job.activity.proposals >= cfg.weights.crowded_proposals \
            and fit < cfg.weights.crowded_min_fit:
        ko.append(f"{job.activity.proposals} propuestas y el encaje no es casi perfecto")

    v_client, n_client = f_client(job, cfg)
    v_comp, n_comp = f_competition(job, cfg, now)
    v_combo, n_combo = f_combo(lanes)
    v_size, n_size, pay = f_pay_size(job, cfg)
    v_speed, n_speed = f_pay_speed(job, cfg)
    v_spec, n_spec = f_specificity(job)
    v_lane = cfg.lanes.lanes[lanes[0].lane].priority if lanes else 0.0

    factors = [
        Factor(name="client", value=v_client, weight=w["client"], note=n_client),
        Factor(name="competition", value=v_comp, weight=w["competition"], note=n_comp),
        Factor(name="portfolio_fit", value=fit, weight=w["portfolio_fit"],
               note=f"análogo: {analog_id}" + (f" · historial: {track_id} ({track_v:.2f})" if track_id else "")),
        Factor(name="skill_combo", value=v_combo, weight=w["skill_combo"], note=n_combo),
        Factor(name="pay_size", value=v_size, weight=w["pay_size"], note=n_size),
        Factor(name="pay_speed", value=v_speed, weight=w["pay_speed"], note=n_speed),
        Factor(name="specificity", value=v_spec, weight=w["specificity"], note=n_spec),
        Factor(name="lane_priority", value=v_lane, weight=w["lane_priority"],
               note=lanes[0].lane if lanes else "-"),
    ]

    # ---- v2 intelligence (every block is behind its flag; all off = v1 behaviour)
    risk = reasons = fp = None
    reposts_n = 0
    if feat.client_risk or feat.policy_verdicts:
        fp = fingerprint(job)
        reposts_n = len((reposts or {}).get(fp, ()))
        prior = repostmod.detect(job, history, now) if history else []
        risk, reasons = risk_index(job, reposts_n, prior)
        if feat.client_risk:
            factors.append(Factor(name="client_risk", value=round(1 - risk, 3),
                                  weight=w.get("client_risk", V2_WEIGHTS["client_risk"]),
                                  note="; ".join(reasons) or "sin alertas"))
    team_fit = capmod.collective_fit(lanes, ctxs) if (ctxs and lanes) else None
    line_weight, ctx_exploratory = _line_weight(lanes, ctxs)
    if feat.capability_scoring and ctxs:
        factors.append(Factor(name="capability_fit", value=team_fit["value"] if team_fit else 0.0,
                              weight=w.get("capability_fit", V2_WEIGHTS["capability_fit"]),
                              note=team_fit["explanation"] if team_fit else "sin contexto profesional"))
    potential = None
    if feat.commercial_potential:
        potential, n_pot = commercial_potential(job, lanes, cfg, team_fit, line_weight)
        factors.append(Factor(name="commercial_potential", value=potential,
                              weight=w.get("commercial_potential", V2_WEIGHTS["commercial_potential"]),
                              note=n_pot))

    total_w = sum(f.weight for f in factors)
    base = 100 * sum(f.value * f.weight for f in factors) / total_w
    if lanes and matched(cfg.lanes.lanes[lanes[0].lane].minor_missing, job.text.lower()):
        base -= 8                        # a tool we don't use lowers the odds, it doesn't kill them
    if matched(cfg.lanes.deferred_start, job.text.lower()):
        base -= 10                       # no start date: the hire is weeks away, if ever
    if cfg.weights.new_client_penalty and is_new_client(job):
        base -= cfg.weights.new_client_penalty   # no history lowers the odds; it never rejects
        warn = [w_ if w_ != "cliente nuevo, sin historial" else
                f"cliente nuevo, sin historial (−{cfg.weights.new_client_penalty:g} pts)" for w_ in warn]

    eng_pts, eng_warn, eng_ko = engagement(job, cfg)
    if cfg.weights.engagement:
        base -= eng_pts                  # competition already in play lowers the odds; never a rejection
        if cfg.weights.engagement and cfg.weights.engagement.interview_points:
            warn = [w_ for w_ in warn if not w_.startswith("ya entrevista a ")]
        warn += eng_warn
        ko += eng_ko

    sj = ScoredJob(job=job, knockouts=ko, warnings=warn, lanes=lanes, flags=fl, factors=factors,
                   expected_pay=pay, analog_id=analog_id,
                   mode=decide_mode(job, lanes, cfg), hook_suggestion=suggest_hook(fl, lanes, fit))

    strengths = None
    if feat.capability_scoring and ctxs and lanes:
        strengths = {}
        for ident in cfg.profiles.identities:
            f_id = capmod.identity_fit(ident, lanes, ctxs)
            if f_id:
                strengths[ident.id] = (f_id["value"], f"{f_id['level_es']} · {f_id['explanation']}")
    route(sj, base, cfg, strengths, ctxs if strengths else None, team_fit["value"] if team_fit else None)
    for k in profile_floor_knockouts(sj, cfg):       # the assigned person's own floors
        if k not in sj.knockouts:
            sj.knockouts.append(k)
    own_fit, own_analog = best_analog(job, lanes, cfg, identity=sj.identity)
    if own_analog != analog_id:
        sj.analog_id = own_analog
        if fit - own_fit > 0.2:
            sj.warnings.append(f"el mejor análogo ({analog_id}) no lo puede citar {sj.identity}")
    sj.probability = round(sigmoid(cfg.weights.bias + cfg.weights.slope * sj.score / 100), 4)
    if pay is not None:
        cost = (job.connects_cost or 16) * cfg.weights.connect_value_usd
        sj.expected_value = round(sj.probability * pay - cost, 2)

    exploratory = bool(lanes and cfg.lanes.lanes[lanes[0].lane].exploratory) or ctx_exploratory
    if risk is not None:
        sj.risk, sj.risk_reasons, sj.client_fingerprint = risk, reasons, fp
        sj.reposted_from = prior
        if prior:
            sj.warnings.append(f"republicación de {', '.join(prior[:3])}")
        sj.client_intel = client_intel(job, risk, reasons, fp, reposts_n)
    sj.commercial_potential = potential
    if ctxs and lanes:
        ident = next(i for i in cfg.profiles.identities if i.id == sj.identity)
        sj.capability = capmod.identity_fit(ident, lanes, ctxs) or team_fit
        sj.portfolio_matches = portfolio_matches(job, lanes, cfg, sj.identity, ctxs)
        if feat.team_combos:
            sj.combo = capmod.suggest_combo(lanes, ctxs)

    restricted_review = False
    if cfg.countries.is_restricted(job.client.country):
        # practically discarded, unless the job is a near-perfect match
        best_fit = max(fit, team_fit["value"] if team_fit else 0.0)
        where = cfg.countries.normalize(job.client.country)
        if best_fit >= cfg.policy.exceptional_fit and sj.score >= cfg.countries.restricted_min_score:
            restricted_review = True
            sj.warnings.append(f"cliente de {where}: solo por encaje excepcional ({best_fit:.2f})")
        else:
            sj.knockouts.append(f"país restringido ({where}): solo con un trabajo excepcional")

    legacy = (not sj.knockouts and sj.score >= cfg.weights.notify_threshold
              and (job.has_details or not cfg.weights.require_details))
    if feat.policy_verdicts:
        # a line's policy is the agency's, not the sender's: competition and fit rules read what
        # Morfe Maison can deliver (collective fit), so the verdict never depends on who is routed
        cap = team_fit or sj.capability
        cap_value = cap["value"] if cap else None
        sj.policy = decide(sj, cfg, cap_value, exploratory)
        if restricted_review and sj.policy.verdict == "pass":
            sj.policy.verdict = "review"
            sj.policy.reasons.append("review: país restringido con encaje excepcional")
        sj.passes = sj.policy.verdict == "pass"
    else:
        sj.passes = legacy
    if exploratory:
        sj.passes = False                # strategic-expansion lanes are review-only, always
        if "carril exploratorio: solo revisión" not in sj.warnings:
            sj.warnings.append("carril exploratorio: solo revisión")
    return sj


def score_all(jobs: list[Job], cfg: Config, now: datetime | None = None,
              history: dict | None = None) -> list[ScoredJob]:
    """``history``: the cross-run repost registry (``State.clients``); None = this batch only."""
    feat = cfg.features
    reposts = repost_index(jobs) if (feat.client_risk or feat.policy_verdicts) else None
    scored = [score_job(j, cfg, now, reposts, history) for j in jobs]
    if feat.policy_verdicts:
        ctxs = capmod.load_contexts(cfg)
        limits = [l.max_alerts_per_day for c in (ctxs.profiles.values() if ctxs else [])
                  for l in c.positioning if l.exploratory and l.max_alerts_per_day is not None]
        cap_exploratory(scored, min(limits) if limits else None)
    scored.sort(key=lambda s: (not s.passes, bool(s.knockouts), -rank_key(s, cfg)))
    return scored
