"""Pick the sending identity and the person tagged in Slack."""

from __future__ import annotations

import math

from .config import Config
from .models import IdentityOption, ScoredJob


def _strength(identity, lanes) -> float:
    """Credibility of an identity for this job: weighted by lane strength."""
    if not lanes:
        return identity.default_strength
    num = sum(h.strength * identity.lane_strength.get(h.lane, identity.default_strength) for h in lanes)
    den = sum(h.strength for h in lanes)
    return num / den if den else identity.default_strength


def growth_value(ident, lane: str | None, ctxs, target: int) -> tuple[float, str]:
    """How much sending this job from ``ident`` would build its holder's OWN Upwork history in the lane,
    where the holder is genuinely able (portfolio evidence) and positioned: (1 - individual credibility)
    x demonstrated capability x positioning line. 0 when the holder already has that history."""
    owner = ctxs.owner(ident.id) if (ctxs and lane) else None
    if owner is None:
        return 0.0, ""
    pc = ctxs.profiles[owner]
    cred = pc.credibility.get(lane)
    individual = min(1.0, (cred.contracts if cred else 0) / max(1, target))
    cap = pc.capability.get(lane)
    able = {"validated": 1.0, "demonstrated": 1.0, "strategic": 0.3}.get(cap.level, 0.0) if cap else 0.0
    line = pc.lane_line(lane)
    positioned = 0.0 if line is None else (1.0 if line.kind == "core" and not line.exploratory else 0.5)
    g = round((1 - individual) * able * positioned, 3)
    return g, (f"crecimiento de {owner}: historial propio {individual:.0%}, "
               f"experiencia {cap.level if cap else 'sin evidencia'}, línea {line.kind if line else '-'}") if g else ""


def route(sj: ScoredJob, base_score: float, cfg: Config,
          strengths: dict[str, tuple[float, str]] | None = None, ctxs=None,
          collective: float | None = None) -> None:
    """``strengths`` (identity -> (strength, reason)) overrides the YAML lane_strength
    for identities the professional model knows (capability_scoring flag).

    With ``profiles.routing`` set and the professional model loaded, the choice weighs two goals:
    the probability of winning (individual + portfolio + the agency's collective credibility) and the
    growth of the holder's own history. Growth only decides between identities whose probability is
    within ``max_sacrifice`` of the best one (and never drops a job under the alert threshold):
    no quotas, no forced distribution."""
    p = cfg.profiles
    w = cfg.weights
    rc = p.routing
    options: list[IdentityOption] = []
    growth: dict[str, tuple[float, str]] = {}
    for ident in p.identities:
        if strengths and ident.id in strengths:
            s, why = strengths[ident.id]
            if ident.via == "agency" and rc.agency_lift and collective:
                lifted = s + (1 - s) * rc.agency_lift * collective      # Morfe Maison backs the proposal
                if lifted > s:
                    why = f"{why} · agencia +{lifted - s:.2f}"
                    s = lifted
        else:
            s = _strength(ident, sj.lanes)
            why = f"credibilidad {s:.2f} en {sj.primary_lane or '-'}"
        score = base_score * (p.identity_floor + (1 - p.identity_floor) * s)
        prob = 1 / (1 + math.exp(-(w.bias + w.slope * score / 100)))
        if rc.growth_weight and ctxs is not None:
            growth[ident.id] = growth_value(ident, sj.primary_lane, ctxs, rc.growth_target_contracts)
        options.append(IdentityOption(identity=ident.id, score=round(score, 1), probability=round(prob, 4),
                                      reason=why))
    pref = {i.id: i.preference for i in p.identities}
    # best score wins; within 1 point the preferred identity wins
    options.sort(key=lambda o: (-round(o.score), pref[o.identity]))
    best = options[0]
    if growth:
        floor_p = best.probability * (1 - rc.max_sacrifice)
        keep_alert = best.score >= w.notify_threshold

        def utility(o: IdentityOption) -> float:
            return o.probability * (1 + rc.growth_weight * growth[o.identity][0])

        able = [o for o in options if o.probability >= floor_p
                and (not keep_alert or o.score >= w.notify_threshold)]
        chosen = max(able, key=lambda o: (round(utility(o), 4), -pref[o.identity]))
        if growth[chosen.identity][0] <= growth[best.identity][0]:
            chosen = best          # growth only decides when the alternative really grows someone's history
        if chosen.identity != best.identity:
            g, gwhy = growth[chosen.identity]
            chosen.reason = (f"{chosen.reason} · {gwhy}; P {chosen.probability:.0%} frente a "
                             f"{best.probability:.0%} de {best.identity}")
            sj.warnings.append(f"ruta de crecimiento: {chosen.identity} ({gwhy})")
            options.remove(chosen)
            options.insert(0, chosen)
            best = chosen
    sj.identity_options = options
    sj.identity = best.identity
    sj.score = best.score

    ident = next(i for i in p.identities if i.id == best.identity)
    lane = sj.primary_lane
    if p.holder_routing and ident.via == "freelancer":
        # a personal profile sends only through its holder: the holder is tagged, whatever the lane
        sj.assignee = ident.sender
        return
    sj.assignee = p.lane_assignee.get(lane, None) if lane else None
    if sj.assignee is None:
        sj.assignee = ident.sender if ident.sender in p.lane_assignee.values() else p.default_assignee
