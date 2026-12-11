"""Smart Search and Dynamic Frequency.

Smart Search
    Turns each person's Strategic Positioning (core and expansion lines, from their
    ProfileContext YAML) into *proposed* Upwork MCP `find_jobs` searches that use the
    native filters instead of filtering after the fact:
        sort=recency, budget_min (fixed-price only), rate_min, proposals_max,
        verified_payment_only, client_hires_min
    Core lines get the full volume. Expansion lines that are ``exploratory`` get their
    own low-volume searches tagged ``exploratory`` so they never crowd the core pipeline.
    "Discovery" searches cover configured lanes that nobody is positioned on, and pairs
    of core lanes (multi-skill jobs where the team has a collective edge).
    Everything is emitted with ``status: proposed``; the fetch agent only runs the
    active ``searches.yaml``, so nothing changes until a reviewed PR moves a search over.

Dynamic Frequency
    Reads the run history (``inbox/<run>/jobs.json``, ``scored.json`` and, when present,
    ``sources.json``) and measures yield per search and per time-of-day bucket. It then
    *recommends* a cadence per bucket between 1 h and 6 h. It is advice: applying it is
    a schedule change that needs approval (flag ``dynamic_frequency``).
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import yaml

from .contracts import PositioningLine, ProfileContext
from .replay import run_time

MIN_EVERY_H = 1
MAX_EVERY_H = 6
BUCKETS = [(0, 6), (6, 12), (12, 18), (18, 24)]
DEFAULT_PROPOSALS_MAX = 15
CORE_LIMIT = 10
EXPLORATORY_LIMIT = 5


# --------------------------------------------------------------------------- smart search

def load_contexts(directory: str | Path) -> list[ProfileContext]:
    """Every ``<person>.yaml`` holding a ProfileContext (agency.yaml and others are skipped)."""
    out = []
    for f in sorted(Path(directory).glob("*.yaml")):
        data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        if "person" in data:
            out.append(ProfileContext(**data))
    return out


def _lane_terms(lane: str, cfg) -> dict[str, float]:
    lanes = getattr(cfg, "lanes", None)
    lc = lanes.lanes.get(lane) if lanes else None
    if lc and lc.terms:
        return lc.terms
    # proposing is not activating: exploratory lanes are read even while their flag is off
    root = getattr(cfg, "root", None)
    exp = Path(root) / "lanes.exploratory.yaml" if root else None
    if exp and exp.exists():
        lane_data = ((yaml.safe_load(exp.read_text(encoding="utf-8")) or {}).get("lanes") or {}).get(lane) or {}
        return lane_data.get("terms") or {}
    return {}


def _norm(q: str) -> str:
    return "".join(q.lower().split()).rstrip("s")


def _queries(lane: str, cfg, n: int = 2) -> list[str]:
    terms = _lane_terms(lane, cfg)
    if not terms:
        return [lane.replace("_", " ")]
    out, seen = [], set()
    for t, _ in sorted(terms.items(), key=lambda kv: (-kv[1], kv[0])):
        if _norm(t) in seen:            # "tech pack" / "techpack" / "ai agents" are one search
            continue
        seen.add(_norm(t))
        out.append(t)
        if len(out) == n:
            break
    return out


def load_agency(directory: str | Path):
    from .contracts import AgencyContext
    for f in sorted(Path(directory).glob("*.yaml")):
        data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        if "agency" in data:
            return AgencyContext(**data)
    return None


def _filters(lane: str, line: PositioningLine, cfg) -> dict:
    lane_cfg = cfg.lanes.lanes.get(lane) if getattr(cfg, "lanes", None) else None
    policy = cfg.policy.for_lane(lane) if getattr(cfg, "policy", None) else None
    budget_min = line.min_budget or (policy.min_fixed if policy else None) or (lane_cfg.min_budget if lane_cfg else None)
    params: dict = {"sort": "recency", "verified_payment_only": True}
    if budget_min:
        params["budget_min"] = int(budget_min)       # fixed-price jobs only; hourly passes through
    if policy and policy.min_rate:
        params["rate_min"] = int(policy.min_rate)
    params["proposals_max"] = (policy.review_proposals if policy and policy.review_proposals
                               else DEFAULT_PROPOSALS_MAX)
    return params


def propose_searches(contexts: list[ProfileContext], cfg, agency=None) -> list[dict]:
    plan: list[dict] = []
    seen: set[tuple] = set()
    covered: set[str] = set()
    core_lanes: list[str] = []

    def add(entry: dict) -> None:
        key = (entry["lane"], json.dumps(entry["params"], sort_keys=True))
        if key in seen:
            # same search already proposed for someone else: record the extra owner
            for e in plan:
                if (e["lane"], json.dumps(e["params"], sort_keys=True)) == key:
                    e["for"] = sorted(set(e["for"]) | set(entry["for"]))
            return
        seen.add(key)
        plan.append(entry)

    for ctx in contexts:
        for line in ctx.positioning:
            exploratory = line.exploratory or line.kind == "expansion"
            for lane in line.lanes:
                covered.add(lane)
                if line.kind == "core" and lane not in core_lanes:
                    core_lanes.append(lane)
                for q in _queries(lane, cfg, n=2):
                    params = {"query": q, **_filters(lane, line, cfg),
                              "limit": EXPLORATORY_LIMIT if exploratory else CORE_LIMIT}
                    if exploratory:
                        params["client_hires_min"] = 1      # expansion: only clients who actually hire
                    add({
                        "lane": lane, "action": "search", "params": params,
                        "line": line.kind, "for": [ctx.person],
                        "tags": ["exploratory"] if exploratory else ["core"],
                        "status": "proposed",
                        "why": f"{line.kind} de {ctx.person}" + (" (exploratorio: solo revisión)" if exploratory else ""),
                    })

    # discovery 1: configured lanes nobody is positioned on (legacy demand we may be missing)
    for lane in sorted(getattr(cfg.lanes, "lanes", {}) if getattr(cfg, "lanes", None) else {}):
        if lane in covered:
            continue
        add({
            "lane": lane, "action": "search",
            "params": {"query": _queries(lane, cfg, 1)[0], "sort": "recency", "verified_payment_only": True,
                       "proposals_max": DEFAULT_PROPOSALS_MAX, "client_hires_min": 1, "limit": EXPLORATORY_LIMIT},
            "line": "discovery", "for": [], "tags": ["discovery"], "status": "proposed",
            "why": "carril configurado sin posicionamiento explícito: medir demanda antes de decidir",
        })
    # discovery 2: the agency's real combinations (validated or demonstrated) -> multi-skill jobs
    # where the team, not one profile, is the competitive edge. Strategic combos are not searched yet.
    for combo in (agency.combos if agency else []):
        if combo.level == "strategic" or not combo.queries:
            continue
        for q in combo.queries:
            add({
                "lane": "+".join(combo.lanes[:3]), "action": "search",
                "params": {"query": q, "sort": "recency", "verified_payment_only": True,
                           "proposals_max": DEFAULT_PROPOSALS_MAX, "limit": EXPLORATORY_LIMIT},
                "line": "discovery", "for": list(combo.members), "tags": ["discovery", "combo", combo.id],
                "status": "proposed",
                "why": f"combinación {combo.id} ({combo.level}): ventaja colectiva",
            })
    return plan


def to_yaml(plan: list[dict]) -> str:
    head = ("# PROPOSED searches generated by `radar search propose`. Nothing here is active.\n"
            "# To activate one, move it to searches.yaml in a reviewed PR.\n"
            "# Filters are native Upwork MCP filters: budget_min applies to fixed-price jobs only.\n")
    return head + yaml.safe_dump({"status": "proposed", "searches": plan}, sort_keys=False, allow_unicode=True,
                                 width=120)


# --------------------------------------------------------------------------- dynamic frequency

def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _parse(ts) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def run_yield(inbox: str | Path) -> dict:
    """Yield per run, per search and per UTC time-of-day bucket."""
    runs = []
    known: set[str] = set()
    per_search: dict[str, dict] = defaultdict(lambda: {"jobs": 0, "unique": 0, "passing": 0})
    passing_ages: list[float] = []
    dirs = [d for d in sorted(Path(inbox).iterdir()) if d.is_dir() and run_time(d) and (d / "jobs.json").exists()]
    for d in dirs:
        t = run_time(d)
        jobs = _load(d / "jobs.json") or []
        scored = _load(d / "scored.json") or []
        sources = _load(d / "sources.json") or {}
        ids = {str(j["id"]) for j in jobs}
        new = ids - known
        known |= ids
        passing = {s["job"]["id"] for s in scored if s.get("passes")}
        for s in scored:
            if s.get("passes"):
                pub = _parse(s["job"].get("published"))
                if pub:
                    passing_ages.append((t - pub).total_seconds() / 3600)
        for jid, srcs in sources.items():
            for src in srcs:
                ps = per_search[src["search_id"]]
                ps["jobs"] += 1
                ps["unique"] += len(srcs) == 1
                ps["passing"] += jid in passing
        runs.append({"run": d.name, "at": t, "jobs": len(ids), "new": len(new), "passing": len(passing)})

    gaps = [(b["at"] - a["at"]).total_seconds() / 3600 for a, b in zip(runs, runs[1:])]
    span_h = sum(gaps) or 1.0
    glob = {
        "runs": len(runs),
        "span_hours": round(span_h, 1),
        "new_per_hour": sum(r["new"] for r in runs[1:]) / span_h,
        "passing_per_hour": sum(r["passing"] for r in runs[1:]) / span_h,
        "median_passing_age_h": round(statistics.median(passing_ages), 1) if passing_ages else None,
        "p90_passing_age_h": round(sorted(passing_ages)[int(0.9 * (len(passing_ages) - 1))], 1) if passing_ages else None,
        "median_gap_h": round(statistics.median(gaps), 1) if gaps else None,
        "max_gap_h": round(max(gaps), 1) if gaps else None,
        "gaps_over_6h": sum(g > 6 for g in gaps),
    }
    buckets = []
    for lo, hi in BUCKETS:
        rs = [r for r in runs if lo <= r["at"].hour < hi]
        buckets.append({"bucket": f"{lo:02d}-{hi:02d}", "runs": len(rs),
                        "new_per_run": statistics.mean(r["new"] for r in rs) if rs else 0.0,
                        "passing_per_run": statistics.mean(r["passing"] for r in rs) if rs else 0.0})
    return {"global": glob, "buckets": buckets, "searches": dict(per_search), "runs": runs}


def recommend_cadence(y: dict) -> dict:
    """Map each bucket's yield to an interval in [1, 6] hours.

    A bucket whose new-job yield is at or above the overall mean gets the base cadence
    (shorter when passing jobs go stale fast); quieter buckets get proportionally longer
    intervals. The base is derived from the median age at which passing jobs were scored:
    fresh jobs win, so if passing jobs are typically found after ~H hours, poll at ~H/2.
    """
    g = y["global"]
    age = g.get("median_passing_age_h") or 4.0
    base = max(MIN_EVERY_H, min(MAX_EVERY_H, round(age / 2)))
    yields = [b["new_per_run"] for b in y["buckets"] if b["runs"]]
    mean = statistics.mean(yields) if yields else 0.0
    out = []
    for b in y["buckets"]:
        if not b["runs"] or mean == 0:
            every = MAX_EVERY_H if not b["runs"] else base
        else:
            ratio = b["new_per_run"] / mean
            every = base if ratio >= 1 else base / max(ratio, base / MAX_EVERY_H)
        out.append({**b, "every_hours": int(max(MIN_EVERY_H, min(MAX_EVERY_H, round(every))))})
    return {"base_every_hours": base, "buckets": out,
            "note": "Recomendación solamente (flag dynamic_frequency apagado): aplicar el cambio de horario "
                    "requiere aprobación."}
