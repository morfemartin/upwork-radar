"""Lane classification and concept flags, driven entirely by lanes.yaml."""

from __future__ import annotations

import re
from functools import lru_cache

from .config import LanesConfig
from .models import Job, LaneHit


@lru_cache(maxsize=4096)
def _pattern(term: str) -> re.Pattern:
    # whole-word, case-insensitive, tolerant to plural "s"/"es" and to - / space variants
    parts = [re.escape(p) for p in re.split(r"[\s\-]+", term.strip().lower()) if p]
    body = r"[\s\-]+".join(parts)
    return re.compile(rf"(?<![a-z0-9]){body}(?:e?s)?(?![a-z0-9])", re.IGNORECASE)


@lru_cache(maxsize=4096)
def _first_token(term: str) -> str:
    parts = [p for p in re.split(r"[\s\-]+", term.strip().lower()) if p]
    return parts[0] if parts else ""


def has(term: str, text: str) -> bool:
    # cheap substring pre-check: a whole-word match needs its first token somewhere in the text
    tok = _first_token(term)
    if tok and tok not in text and tok not in text.lower():
        return False
    return bool(_pattern(term).search(text))


def matched(terms: dict[str, float] | list[str], text: str) -> list[str]:
    keys = terms.keys() if isinstance(terms, dict) else terms
    return [t for t in keys if has(t, text)]


def _weighted(terms: dict[str, float], title: str, body: str, title_mult: float) -> tuple[float, list[str]]:
    total, hits = 0.0, []
    for term, w in terms.items():
        if has(term, title):
            total += w * title_mult
            hits.append(term)
        elif has(term, body):
            total += w
            hits.append(term)
    return total, hits


_SEP = re.compile(r"\s[|\u2013\u2014-]\s|[|(\[,;]|\s(?:for|to|with|in|on|of|from|at|by|needed|wanted)\s", re.IGNORECASE)
_HEAD_OK = {"designer", "designers", "design", "designs", "redesign", "creation", "creator", "creators",
            "developer", "developers", "development", "build", "builder", "artist", "artists", "illustrator",
            "animator", "expert", "needed", "wanted", "required", "project", "projects", "package", "refresh",
            "update", "setup", "help", "work", "service", "services", "file", "files", "creator", "maker",
            "concept", "concepts", "set", "pack", "&", "and"}
_COORD = re.compile(r"\s(?:and|&|\+|or)\s|/", re.IGNORECASE)


def _focus(title: str) -> tuple[str, str]:
    """The noun phrase that names what is bought: after a colon when that part names a deliverable
    ("Acme Website: 3D motion video"), else before it; cut at the first preposition or separator."""
    head, _, tail = title.partition(":")
    return head, tail


def _deliverables_in(phrase: str, cfg: LanesConfig) -> list[tuple[int, int, str, str]]:
    """(start, end, term, lane) without overlaps; on overlap the match that ends last wins (English
    noun phrases are head-final: "promotional video editor" is an editor), then the longest."""
    found = []
    for term, lane in cfg.deliverables.items():
        if lane in cfg.lanes:
            for m in _pattern(term).finditer(phrase):
                found.append((m.start(), m.end(), term, lane))
    found.sort(key=lambda f: (-f[1], -(f[1] - f[0])))
    kept: list[tuple[int, int, str, str]] = []
    for f in found:
        if all(f[1] <= k[0] or f[0] >= k[1] for k in kept):
            kept.append(f)
    return sorted(kept)


def main_deliverable(title: str, cfg: LanesConfig) -> tuple[str, str] | None:
    """(term, lane) of the deliverable the client is buying, or None when the title does not say it
    unambiguously. Reads the main noun phrase of the title: its head (last deliverable) decides;
    coordinated deliverables of different lanes ("Logo and Website Design") decide nothing, the topic
    ranking stays. Only lanes in this config count (exploratory ones only when their flag is on)."""
    low = title.lower()
    services = [(m.start(), t) for t in cfg.services
                if cfg.deliverables.get(t) in cfg.lanes for m in [_pattern(t).search(low)] if m]
    if services:
        term = min(services)[1]
        return term, cfg.deliverables[term]
    head, tail = _focus(low)
    for part in ([tail, head] if tail.strip() else [head]):
        phrase = _SEP.split(part.strip())[0]
        hits = _deliverables_in(phrase, cfg)
        if not hits:
            continue
        lanes = {h[3] for h in hits}
        if len(lanes) > 1 and _COORD.search(phrase):
            return None
        # the deliverable must be the HEAD of the phrase: only role/action words may follow it
        # ("Logo Designer", "Website Design"); "Website Marketing Video Editor" is not a website
        rest = _COORD.split(phrase[hits[-1][1]:])[0].split()
        if any(w.strip(".!?'\"") not in _HEAD_OK for w in rest):
            return None
        return hits[-1][2], hits[-1][3]
    return None


def classify(job: Job, cfg: LanesConfig) -> list[LaneHit]:
    """Return lanes over `min_strength`, strongest first; the lane of the title's main deliverable
    (if any) goes first, because it is what the client is buying."""
    title = job.title.lower()
    body = f"{job.description}\n{' '.join(job.skills)}".lower()
    out: list[LaneHit] = []
    for name, lane in cfg.lanes.items():
        pos, hits = _weighted(lane.terms, title, body, cfg.title_multiplier)
        neg, _ = _weighted(lane.negative, title, body, cfg.title_multiplier)
        strength = max(0.0, min(1.0, (pos - neg) / cfg.saturation))
        if strength >= cfg.min_strength:
            out.append(LaneHit(lane=name, strength=round(strength, 3), terms=hits))
    out.sort(key=lambda h: (-h.strength, -cfg.lanes[h.lane].priority))
    main = main_deliverable(title, cfg) if (out and cfg.deliverables) else None
    if main and out[0].lane != main[1]:
        term, lane = main
        hit = next((h for h in out if h.lane == lane), None)
        if hit is None and _weighted(cfg.lanes[lane].negative, title, "", 1)[0] > 0:
            return out                   # the title itself rules that lane out ("house painting")
        if hit is None:                  # topic words point elsewhere, but this is what is bought
            hit = LaneHit(lane=lane, strength=out[0].strength, terms=[])
        else:
            out.remove(hit)
        hit.terms = [f"entregable: {term}"] + [t for t in hit.terms if not t.startswith("entregable")]
        out.insert(0, hit)
    return out


def global_negative(job: Job, cfg: LanesConfig) -> tuple[float, list[str]]:
    return _weighted(cfg.negative_global, job.title.lower(), job.description.lower(), cfg.title_multiplier)


def flags(job: Job, cfg: LanesConfig) -> list[str]:
    text = job.text.lower()
    return sorted(f for f, terms in cfg.flags.items() if matched(terms, text))
