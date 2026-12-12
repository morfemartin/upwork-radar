"""Commercial Learning with an explicit epistemic ladder.

    fact         something that happened, read from a source (an event, a record)
    observation  a pattern seen in facts, not yet tested
    hypothesis   a claim worth testing. EVERY AI-generated insight starts here.
    validated    a hypothesis that passed every gate below AND its holder approved it
    rule         a validated learning turned into config/prompt through a reviewed PR
    rejected     tested and not supported
    retired      once true, no longer (market changed, profile changed)

Gates from hypothesis to validated (all required):
  1. sample       >= 30 mature proposals in each variant
  2. maturity     a proposal counts only >= 14 days after it was submitted
  3. windows      >= 2 independent time windows show an effect with the same sign
  4. interval     the 95% interval of the difference (Newcombe / Wilson) excludes 0
  5. leakage      evidence was collected after the hypothesis was stated and observed
                  no later than the evaluation date
  6. approval     the profile holder approved it (approved_by / approved_at)

The code never promotes to ``rule``: a rule is a config change and goes through a PR.

Files: knowledge/learnings/<id>.yaml
"""

from __future__ import annotations

import math
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from .store import atomic_write

Level = Literal["fact", "observation", "hypothesis", "validated", "rule", "rejected", "retired"]
Origin = Literal["data", "human", "ai"]
LADDER: list[str] = ["fact", "observation", "hypothesis", "validated", "rule", "rejected", "retired"]

MIN_SAMPLE = 30
MATURITY_DAYS = 14
MIN_WINDOWS = 2
Z95 = 1.959964


class Sample(BaseModel):
    """One mature-able proposal used as evidence."""
    variant: Literal["a", "b"]
    submitted: date
    observed: date | None = None          # when the outcome became known (None: still open)
    success: bool = False


class Learning(BaseModel):
    id: str
    title: str
    statement: str
    level: Level = "hypothesis"
    origin: Origin = "ai"
    scope: str = "team"                    # "team" or a person key
    lane: str | None = None
    privacy: Literal["S", "P"] = "S"
    created: date
    metric: str = "interview"              # the success definition used by samples
    variant_a: str = ""                    # control
    variant_b: str = ""                    # treatment
    samples: list[Sample] = Field(default_factory=list)
    approved_by: str | None = None
    approved_at: date | None = None
    rule_pr: str | None = None             # set by a human when the PR that encodes it merges
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _origin_rules(self) -> "Learning":
        if self.origin == "ai" and self.level in ("fact", "observation"):
            raise ValueError("AI-generated insights start as hypothesis, never as fact or observation")
        if self.level == "rule" and not self.rule_pr:
            raise ValueError("a rule needs the PR that encoded it (rule_pr)")
        if self.level == "validated" and not (self.approved_by and self.approved_at):
            raise ValueError("validated needs the holder's approval (approved_by, approved_at)")
        return self


# --------------------------------------------------------------------------- statistics

def wilson(successes: int, n: int, z: float = Z95) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def newcombe_diff(sa: int, na: int, sb: int, nb: int, z: float = Z95) -> tuple[float, float, float]:
    """Difference pb - pa with Newcombe's hybrid score interval (method 10)."""
    pa, pb = (sa / na if na else 0.0), (sb / nb if nb else 0.0)
    la, ua = wilson(sa, na, z)
    lb, ub = wilson(sb, nb, z)
    d = pb - pa
    lo = d - math.sqrt((pb - lb) ** 2 + (ua - pa) ** 2)
    hi = d + math.sqrt((ub - pb) ** 2 + (pa - la) ** 2)
    return d, lo, hi


# --------------------------------------------------------------------------- gates

class GateResult(BaseModel):
    gate: str
    ok: bool
    detail: str


def _rate(samples: list[Sample], variant: str) -> tuple[int, int]:
    s = [x for x in samples if x.variant == variant]
    return sum(x.success for x in s), len(s)


def check(lrn: Learning, as_of: date | None = None) -> list[GateResult]:
    as_of = as_of or datetime.now(timezone.utc).date()
    mature = [s for s in lrn.samples if (as_of - s.submitted).days >= MATURITY_DAYS]
    out: list[GateResult] = []

    leaks = [s for s in lrn.samples if s.submitted < lrn.created or (s.observed and s.observed > as_of)]
    out.append(GateResult(gate="leakage", ok=not leaks,
                          detail=f"{len(leaks)} muestra(s) anteriores a la hipótesis u observadas después de la fecha"
                          if leaks else "evidencia prospectiva y anterior a la evaluación"))
    clean = [s for s in mature if s not in leaks]

    out.append(GateResult(gate="maturity", ok=bool(clean),
                          detail=f"{len(clean)} de {len(lrn.samples)} muestras con >= {MATURITY_DAYS} días"))

    sa, na = _rate(clean, "a")
    sb, nb = _rate(clean, "b")
    out.append(GateResult(gate="sample", ok=na >= MIN_SAMPLE and nb >= MIN_SAMPLE,
                          detail=f"A={na}, B={nb} maduras (mínimo {MIN_SAMPLE} por variante)"))

    d, lo, hi = newcombe_diff(sa, na, sb, nb)
    out.append(GateResult(gate="interval", ok=na > 0 and nb > 0 and (lo > 0 or hi < 0),
                          detail=f"diferencia B-A {d:+.1%} [IC95 {lo:+.1%}, {hi:+.1%}]"))

    windows = split_windows(clean, MIN_WINDOWS)
    signs = []
    for w in windows:
        wa, wna = _rate(w, "a")
        wb, wnb = _rate(w, "b")
        if wna and wnb:
            signs.append(math.copysign(1, (wb / wnb) - (wa / wna)) if (wb / wnb) != (wa / wna) else 0)
        else:
            signs.append(0)
    overall = math.copysign(1, d) if d else 0
    agree = (len(windows) >= MIN_WINDOWS and overall != 0 and all(sg == overall for sg in signs))
    out.append(GateResult(gate="windows", ok=agree,
                          detail=f"{len(windows)} ventana(s), signos {['+' if s > 0 else '-' if s < 0 else '0' for s in signs]}"))

    out.append(GateResult(gate="approval", ok=bool(lrn.approved_by and lrn.approved_at),
                          detail=f"aprobada por {lrn.approved_by}" if lrn.approved_by
                          else f"falta la aprobación de {lrn.scope}"))
    return out


def split_windows(samples: list[Sample], k: int) -> list[list[Sample]]:
    """k consecutive, non-overlapping windows by submission date, balanced by count."""
    s = sorted(samples, key=lambda x: x.submitted)
    if len(s) < k:
        return [s] if s else []
    size = math.ceil(len(s) / k)
    return [s[i:i + size] for i in range(0, len(s), size)]


def can_validate(lrn: Learning, as_of: date | None = None) -> bool:
    return lrn.level == "hypothesis" and all(g.ok for g in check(lrn, as_of))


def promote(lrn: Learning, as_of: date | None = None) -> Learning:
    """hypothesis -> validated only when every gate passes. Never to rule."""
    if not can_validate(lrn, as_of):
        failing = [g.gate for g in check(lrn, as_of) if not g.ok]
        raise ValueError(f"{lrn.id} no puede validarse: falla {', '.join(failing) or 'nivel'}")
    return lrn.model_copy(update={"level": "validated"})


def reject(lrn: Learning, reason: str) -> Learning:
    return lrn.model_copy(update={"level": "rejected", "notes": [*lrn.notes, reason]})


# --------------------------------------------------------------------------- storage

def load(path: str | Path) -> Learning:
    return Learning(**yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def save(lrn: Learning, directory: str | Path) -> Path:
    path = Path(directory) / f"{lrn.id}.yaml"
    atomic_write(path, yaml.safe_dump(lrn.model_dump(mode="json", exclude_none=True), allow_unicode=True,
                                      sort_keys=False))
    return path


def load_dir(directory: str | Path) -> list[Learning]:
    d = Path(directory)
    return [load(p) for p in sorted(d.glob("*.yaml"))] if d.exists() else []


def ladder_counts(items: list[Learning]) -> dict[str, int]:
    return {lvl: sum(1 for i in items if i.level == lvl) for lvl in LADDER}


def new_hypothesis(id: str, title: str, statement: str, origin: Origin = "ai", **kw) -> Learning:
    """Entry point for insights produced by agents: always a hypothesis."""
    return Learning(id=id, title=title, statement=statement, level="hypothesis", origin=origin,
                    created=kw.pop("created", datetime.now(timezone.utc).date()), **kw)


__all__ = ["Learning", "Sample", "check", "promote", "reject", "load", "save", "load_dir", "ladder_counts",
           "new_hypothesis", "newcombe_diff", "wilson", "split_windows"]
