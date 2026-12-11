"""Compare the implemented commercial configuration with the agreed commercial policy.

The agreed policy is a hand-written file (``knowledge/commercial-policy.yaml`` in the ops repo)
that cites where each rule was decided. This module never writes configuration: it only reports
OK, DISCREPANCIA (config contradicts a written rule) or SIN POLÍTICA (a value exists with no
written rule behind it, so the team must confirm it). Strategy options that are not active are
reported as PENDIENTE (an open decision), never as discrepancies.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from .capability import load_contexts
from .config import Config, LanePolicy

OK, DIFF, NOPOLICY, PENDING = "OK", "DISCREPANCIA", "SIN POLÍTICA ESCRITA", "PENDIENTE"
_FIELDS = ("min_fixed", "review_fixed", "min_rate", "review_rate", "max_proposals", "review_proposals", "min_fit")


@dataclass
class Finding:
    status: str
    where: str
    detail: str
    source: str = ""


def load_agreed(path: str | Path) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}


def _eq(a, b) -> bool:
    return a is not None and b is not None and float(a) == float(b)


def audit(cfg: Config, agreed: dict) -> list[Finding]:
    out: list[Finding] = []
    rules: dict = agreed.get("lanes") or {}
    for lane in sorted(set(cfg.lanes.lanes) | set(cfg.policy.lanes)):
        rule = rules.get(lane) or {}
        src = "; ".join(rule.get("sources") or [])
        written = {f: rule.get(f) for f in _FIELDS if rule.get(f) is not None}
        own = cfg.policy.lanes.get(lane, LanePolicy())
        if not written:
            vals = {f: getattr(own, f) for f in _FIELDS if getattr(own, f) is not None}
            if vals:
                out.append(Finding(NOPOLICY, f"policy.yaml · {lane}", f"{vals}: confirmar con el equipo"))
        for f, want in written.items():
            have = getattr(own, f)
            if have is None and f in ("min_rate", "review_rate"):
                have = getattr(cfg.policy.default, f)   # default applies to every lane
            out.append(Finding(OK if _eq(have, want) else DIFF, f"policy.yaml · {lane}.{f}",
                               f"configurado {have} · acordado {want}", src))
        lc = cfg.lanes.lanes.get(lane)
        if lc is not None and lc.min_budget is not None and "min_fixed" in written:
            ok = _eq(lc.min_budget, written["min_fixed"])
            out.append(Finding(OK if ok else DIFF, f"lanes.yaml · {lane}.min_budget",
                               f"configurado {lc.min_budget} · acordado {written['min_fixed']} "
                               "(respaldo si policy.yaml no define el carril)", src))
    out += _audit_strategies(cfg, rules)
    out += _audit_profiles(cfg, rules, agreed.get("profiles") or {})
    out += _audit_person_policies(cfg, agreed.get("profiles") or {})
    out += _audit_routing(cfg)
    return out


def _audit_person_policies(cfg: Config, people: dict) -> list[Finding]:
    """policy.yaml `profiles` (a person's own policy) against that person's written decision."""
    out: list[Finding] = []
    for person in sorted(set(cfg.policy.profiles) | set(people)):
        rule = people.get(person) or {}
        src = "; ".join(rule.get("sources") or [])
        written = rule.get("lanes") or {}
        mine = cfg.policy.profiles.get(person) or {}
        for lane in sorted(set(written) | set(mine)):
            want, have = written.get(lane) or {}, mine.get(lane)
            for f in _FIELDS:
                w, h = want.get(f), getattr(have, f) if have is not None else None
                if w is None and h is None:
                    continue
                where = f"policy.yaml · profiles.{person}.{lane}.{f}"
                if w is None:
                    out.append(Finding(NOPOLICY, where, f"{h}: confirmar con {person}"))
                else:
                    out.append(Finding(OK if _eq(h, w) else DIFF, where, f"configurado {h} · acordado {w}", src))
    return out


def _audit_routing(cfg: Config) -> list[Finding]:
    """A personal (freelancer) profile sends only through its holder."""
    out: list[Finding] = []
    ctx = load_contexts(cfg)
    for ident in cfg.profiles.identities:
        if ident.via != "freelancer":
            continue
        owner = ctx.owner(ident.id) if ctx else None
        where = f"profiles.yaml · {ident.id}.sender"
        if owner is None:
            out.append(Finding(NOPOLICY, where, "perfil personal sin titular en knowledge/profiles"))
        else:
            out.append(Finding(OK if ident.sender == owner else DIFF, where,
                               f"envía {ident.sender} · titular {owner} (el envío es del titular)"))
    return out


def _audit_strategies(cfg: Config, rules: dict) -> list[Finding]:
    out: list[Finding] = []
    folder = Path(cfg.root or ".") / "strategy"
    if not folder.is_dir():
        return out
    for f in sorted(folder.glob("*.yaml")):
        data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        rule = rules.get(f.stem) or {}
        for name, opt in (data.get("options") or {}).items():
            where = f"strategy/{f.name} · {name}"
            if name != data.get("active"):
                out.append(Finding(PENDING, where, f"{opt} (opción no activa: decisión abierta)"))
                continue
            bad = [k for k in _FIELDS if rule.get(k) is not None and k in opt and not _eq(opt[k], rule[k])]
            out.append(Finding(DIFF if bad else OK, where + " (activa)",
                               f"{opt}" + (f" · difiere en {bad} del acuerdo" if bad else ""),
                               "; ".join(rule.get("sources") or [])))
    return out


def _audit_profiles(cfg: Config, rules: dict, people: dict | None = None) -> list[Finding]:
    out: list[Finding] = []
    ctx = load_contexts(cfg)
    if ctx is None:
        return out
    for person, pc in sorted(ctx.profiles.items()):
        for n, line in enumerate(pc.positioning, 1):
            if line.min_budget is None:
                continue
            for lane in line.lanes:
                own = (((people or {}).get(person) or {}).get("lanes") or {}).get(lane)
                rule = {**(rules.get(lane) or {}), **({"search_min": own["min_fixed"],
                                                       "sources": (people[person].get("sources") or [])}
                                                      if own and own.get("min_fixed") else {})}
                where = f"perfil {person} · línea {n} ({line.kind}) · {lane}.min_budget"
                want = rule.get("search_min", rule.get("min_fixed"))
                if want is None:
                    out.append(Finding(NOPOLICY, where, f"{line.min_budget}: confirmar con el equipo"))
                else:
                    out.append(Finding(OK if _eq(line.min_budget, want) else DIFF, where,
                                       f"configurado {line.min_budget} · acordado {want}",
                                       "; ".join(rule.get("sources") or [])))
    return out
