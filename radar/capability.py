"""Four-dimension professional model: what each person (and the agency) can credibly offer.

Dimensions (contracts.py):
  Historical Credibility   Upwork contracts and reviews per lane          -> evidence "validated"
  Current Capability       delivered work with evidence ids (portfolio)   -> "validated" / "demonstrated"
  Strategic Positioning    core and expansion lines the person aims at    -> "strategic"
  Collective Capability    combinations of members (agency combos)

Principle: history does not cap positioning. A core line the person is moving into
still produces fit, so the radar keeps surfacing it; but the evidence level reported
is always the strongest *proof* available, so a brief never presents a capability
under development as proven.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .config import Config
from .contracts import AgencyContext, Combo, ProfileContext
from .models import LaneHit

DEFAULT_LEVEL_WEIGHTS = {"validated": 1.0, "demonstrated": 0.75, "strategic": 0.4}
LEVEL_RANK = {"validated": 3, "demonstrated": 2, "strategic": 1, None: 0}
LEVEL_ES = {"validated": "experiencia validada", "demonstrated": "capacidad demostrada",
            "strategic": "potencial estratégico"}


@dataclass
class Contexts:
    profiles: dict[str, ProfileContext] = field(default_factory=dict)
    agency: AgencyContext | None = None
    level_weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_LEVEL_WEIGHTS))

    def owner(self, identity: str) -> str | None:
        """Person who owns a sending identity (not who operates it)."""
        return next((p for p, c in self.profiles.items() if identity in c.identities), None)


_CACHE: dict[tuple, Contexts] = {}


def load_contexts(cfg: Config) -> Contexts | None:
    """Contexts from ``features.context_dir`` (relative to the config dir); None when unset."""
    rel = cfg.features.context_dir
    if not rel:
        return None
    root = (Path(cfg.root or ".") / rel).resolve()
    stamp = tuple(sorted((f.name, f.stat().st_mtime_ns) for f in root.glob("*.yaml"))) if root.is_dir() else ()
    if (root, stamp) in _CACHE:          # a profile edited on disk is read again
        return _CACHE[(root, stamp)]
    ctx = Contexts()
    if root.is_dir():
        for f in sorted(root.glob("*.yaml")):
            data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            if "agency" in data:
                weights = data.pop("level_weights", None)
                if weights:
                    ctx.level_weights.update(weights)
                ctx.agency = AgencyContext(**data)
            elif "person" in data:
                ctx.profiles[data["person"]] = ProfileContext(**data)
    _CACHE[(root, stamp)] = ctx
    return ctx


@dataclass
class LaneFit:
    lane: str
    value: float
    level: str | None
    line: str | None              # "core" | "expansion" | None
    exploratory: bool
    why: str


def lane_fit(ctx: ProfileContext, lane: str, weights: dict[str, float]) -> LaneFit:
    proof, level, why = 0.0, None, []
    cred = ctx.credibility.get(lane)
    if cred and cred.contracts > 0:
        v = min(1.0, 0.6 + 0.08 * cred.contracts + 0.04 * min(cred.reviews, 5))
        if cred.avg_rating is not None:
            v *= max(0.5, min(1.0, cred.avg_rating / 5))
        proof, level = v * weights["validated"], "validated"
        why.append(f"{cred.contracts} contratos" + (f", {cred.avg_rating:g}★" if cred.avg_rating else ""))
    cap = ctx.capability.get(lane)
    if cap:
        v = weights[cap.level] * min(1.0, 0.7 + 0.1 * len(cap.evidence))
        if v > proof:
            proof = v
        if LEVEL_RANK[cap.level] > LEVEL_RANK[level]:
            level = cap.level
        why.append(f"{cap.level}: {len(cap.evidence)} evidencia(s)")
    line = ctx.lane_line(lane)
    pos = 0.0
    if line:
        pos = weights["strategic"] * (0.5 + 0.5 * line.weight) + (0.2 if line.kind == "core" else 0.0)
        if level is None:
            level = "strategic"
        why.append(f"línea {line.kind}{' (exploratoria)' if line.exploratory else ''}")
    value = max(proof, pos)
    if line and line.kind == "core":
        value = min(1.0, value + 0.1 * line.weight)        # positioning lifts, history does not cap
    return LaneFit(lane=lane, value=round(value, 3), level=level, line=line.kind if line else None,
                   exploratory=bool(line and line.exploratory), why="; ".join(why) or "sin evidencia")


def capability_fit(lanes: list[LaneHit], ctx: ProfileContext | None, weights: dict[str, float]) -> dict | None:
    """Fit of one person for the job's lanes, weighted by lane strength."""
    if ctx is None or not lanes:
        return None
    fits = [lane_fit(ctx, h.lane, weights) for h in lanes]
    den = sum(h.strength for h in lanes)
    value = sum(f.value * h.strength for f, h in zip(fits, lanes)) / den if den else 0.0
    primary = fits[0]
    return {
        "person": ctx.person,
        "value": round(value, 3),
        "level": primary.level,
        "level_es": LEVEL_ES.get(primary.level, "sin evidencia"),
        "line": primary.line,
        "exploratory": primary.exploratory,
        "explanation": f"{primary.lane}: {primary.why}",
        "per_lane": {f.lane: {"value": f.value, "level": f.level, "line": f.line} for f in fits},
    }


def identity_fit(identity, lanes: list[LaneHit], ctxs: Contexts) -> dict | None:
    """Fit for a sending identity: its owner's profile, or the collective for agency identities."""
    owner = ctxs.owner(identity.id)
    if owner:
        return capability_fit(lanes, ctxs.profiles[owner], ctxs.level_weights)
    if identity.via == "agency":
        return collective_fit(lanes, ctxs)
    return None


def collective_fit(lanes: list[LaneHit], ctxs: Contexts) -> dict | None:
    """Best member per lane: what the team can deliver together."""
    if not lanes or not ctxs.profiles:
        return None
    per_lane, total = {}, 0.0
    members = set(ctxs.agency.members) if ctxs.agency else set(ctxs.profiles)
    pool = {p: c for p, c in ctxs.profiles.items() if p in members} or ctxs.profiles
    for h in lanes:
        owner, best = max(((p, lane_fit(c, h.lane, ctxs.level_weights)) for p, c in pool.items()),
                          key=lambda pf: (pf[1].value, LEVEL_RANK[pf[1].level]))
        per_lane[h.lane] = {"value": best.value, "level": best.level, "line": best.line, "person": owner}
        total += best.value * h.strength
    den = sum(h.strength for h in lanes)
    primary = per_lane[lanes[0].lane]
    return {
        "person": "agency",
        "value": round(total / den, 3) if den else 0.0,
        "level": primary["level"],
        "level_es": LEVEL_ES.get(primary["level"], "sin evidencia"),
        "line": primary["line"],
        "exploratory": False,
        "explanation": "capacidad colectiva: " + ", ".join(f"{l}→{v['person']}" for l, v in per_lane.items()),
        "per_lane": per_lane,
    }


def suggest_combo(lanes: list[LaneHit], ctxs: Contexts) -> dict | None:
    """Member combination for a multi-lane job: a known combo if one covers it, else best per lane."""
    if len(lanes) < 2:
        return None
    job_lanes = {h.lane for h in lanes}
    best: tuple[float, int, Combo] | None = None
    for c in (ctxs.agency.combos if ctxs.agency else []):
        cover = len(job_lanes & set(c.lanes)) / len(job_lanes)
        key = (cover, LEVEL_RANK[c.level])
        if cover >= 0.5 and (best is None or key > best[:2]):
            best = (cover, LEVEL_RANK[c.level], c)
    if best:
        c = best[2]
        return {"id": c.id, "members": c.members, "lanes": c.lanes, "coverage": round(best[0], 2),
                "level": c.level, "level_es": LEVEL_ES[c.level], "evidence": c.evidence, "note": c.note}
    coll = collective_fit(lanes, ctxs)
    if not coll:
        return None
    members = sorted({v["person"] for v in coll["per_lane"].values()})
    if len(members) < 2:
        return None
    weakest = min((v["level"] for v in coll["per_lane"].values()), key=lambda l: LEVEL_RANK[l])
    return {"id": "ad-hoc", "members": members, "lanes": sorted(job_lanes), "coverage": 1.0,
            "level": weakest, "level_es": LEVEL_ES.get(weakest, "sin evidencia"), "evidence": [],
            "note": "combinación sugerida por el mejor integrante de cada arista (sin caso conjunto previo)"}


def evidence_level_of_item(item_id: str, ctxs: Contexts | None) -> str:
    if ctxs:
        best = None
        for c in ctxs.profiles.values():
            for cap in c.capability.values():
                if item_id in cap.evidence and LEVEL_RANK[cap.level] > LEVEL_RANK[best]:
                    best = cap.level
        if ctxs.agency:
            for combo in ctxs.agency.combos:
                if item_id in combo.evidence and LEVEL_RANK[combo.level] > LEVEL_RANK[best]:
                    best = combo.level
        if best:
            return best
    return "demonstrated"
