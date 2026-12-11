"""Business Intelligence Dashboard: one self-contained static HTML file.

Built only from shared (class S) data: the radar state, the shared event log, the
scored runs, the learnings ladder and, optionally, aggregate Connects totals each
holder chose to export. No external assets, no scripts, no client text: job titles
and descriptions (untrusted client content) never appear, only ids and aggregates.
"""

from __future__ import annotations

import html
import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import learning, tracking
from .events import EventLog
from .replay import run_time
from .state import State

FUNNEL = ["scored", "pass", "brief", "announced", "published", "submitted", "viewed", "interview", "won"]
_REACHED = {  # statuses that imply a funnel stage was reached
    "submitted": {"submitted", "viewed", "interview", "offer", "won", "lost", "no_reply", "withdrawn"},
    "viewed": {"viewed", "interview", "offer", "won"},
    "interview": {"interview", "offer", "won"},
    "won": {"won"},
}
POST_PUBLICATION = ["submitted", "viewed", "interview", "won"]
_OUTCOME_EVENTS = {"proposal_submitted", "proposal_viewed", "interview", "offer", "won", "lost",
                   "no_reply", "withdrawn", "decision_sent", "connects_spent"}
UNSYNCED = "sin datos sincronizados"


def _age_hours(job: dict, now: datetime | None) -> float | None:
    pub = job.get("published")
    if not pub or now is None:
        return None
    try:
        d = datetime.fromisoformat(str(pub).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return (now - d).total_seconds() / 3600


def scan_runs(inbox: str | Path | None) -> dict:
    """Unique jobs, passing jobs and per lane/identity stats from inbox/*/scored.json."""
    jobs: dict[str, dict] = {}
    if inbox and Path(inbox).exists():
        for d in sorted(Path(inbox).iterdir()):
            f = d / "scored.json"
            if not f.exists():
                continue
            now = run_time(d)
            for s in json.loads(f.read_text(encoding="utf-8")):
                jid = s["job"]["id"]
                lane = (s.get("lanes") or [{}])[0].get("lane") if s.get("lanes") else None
                rec = jobs.setdefault(jid, {"lane": lane, "identity": s.get("identity"), "passes": False,
                                            "age": None, "runs": 0, "ko": []})
                rec["runs"] += 1
                rec["lane"] = lane or rec["lane"]
                rec["identity"] = s.get("identity") or rec["identity"]
                if s.get("passes"):
                    rec["passes"] = True
                    a = _age_hours(s["job"], now)
                    if a is not None and (rec["age"] is None or a < rec["age"]):
                        rec["age"] = a
                elif s.get("knockouts"):
                    rec["ko"] = s["knockouts"]
    return jobs


def _group(jobs: dict[str, dict], key: str) -> list[dict]:
    g: dict[str, list[dict]] = defaultdict(list)
    for r in jobs.values():
        g[r.get(key) or ("sin carril" if key == "lane" else "—")].append(r)
    rows = []
    for k, rs in g.items():
        passing = [r for r in rs if r["passes"]]
        ages = [r["age"] for r in passing if r["age"] is not None]
        rows.append({"key": k, "jobs": len(rs), "pass": len(passing),
                     "rate": len(passing) / len(rs) if rs else 0.0,
                     "median_age_h": statistics.median(ages) if ages else None})
    return sorted(rows, key=lambda r: -r["jobs"])


def collect(state_path: str | Path | None = None, events_dir: str | Path | None = None,
            inbox: str | Path | None = None, learnings_dir: str | Path | None = None,
            connects_totals: str | Path | None = None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    st = State(state_path) if state_path else None
    events = [e for e in EventLog(events_dir).read() if e.privacy == "S"] if events_dir else []
    opps = tracking.derive(st, events)
    runs = scan_runs(inbox)

    reached = Counter()
    for o in opps.values():
        seen = {o.status} | {h[1] for h in o.history}
        for stage, statuses in _REACHED.items():
            if seen & statuses:
                reached[stage] += 1
    seen_state = st.seen if st else {}
    briefs = sum(1 for i in seen_state.values() if i.get("brief"))
    announced = sum(1 for o in opps.values()
                    if ({o.status} | {h[1] for h in o.history}) & {"announced", "drafted", "published"}
                    or (seen_state.get(o.job_id, {}).get("archived_from") in ("announced", "published")))
    published = sum(1 for i in seen_state.values()
                    if i.get("stage") == "published" or i.get("archived_from") == "published")
    funnel = {
        "scored": len(runs) or len(seen_state), "pass": sum(r["passes"] for r in runs.values()),
        "brief": briefs, "announced": announced, "published": published,
        "submitted": reached["submitted"], "viewed": reached["viewed"],
        "interview": reached["interview"], "won": reached["won"],
    }

    backlog = []
    for jid, i in seen_state.items():
        if i.get("stage") in ("announced", "queued", "uncertain"):
            o = opps.get(jid)
            age = o.age_days(now) if o else None
            backlog.append({"job": jid, "stage": i.get("stage"), "lane": i.get("lane"), "assignee": i.get("assignee"),
                            "age_days": age, "queued_runs": i.get("queued_runs")})
    backlog.sort(key=lambda b: -(b["age_days"] or 0))
    archived = Counter(i.get("archived_reason") or "—" for i in seen_state.values() if i.get("stage") == "archived")

    per_profile: dict[str, Counter] = defaultdict(Counter)
    for jid, i in seen_state.items():
        if i.get("assignee"):
            per_profile[i["assignee"]][i.get("stage") or ("announced" if i.get("notified") else "scored")] += 1

    learnings = learning.ladder_counts(learning.load_dir(learnings_dir)) if learnings_dir else {}
    totals_path = Path(connects_totals) if connects_totals else None
    totals = json.loads(totals_path.read_text(encoding="utf-8")) if totals_path and totals_path.exists() else {}

    # Data availability: a 0 only means "no activity" when the source was actually read.
    syncs = [e for e in events if e.type == "sync_completed"]
    last_sync: dict[str, str] = {}
    for e in syncs:
        who = e.profile or e.payload.get("person") or "—"
        last_sync[who] = max(last_sync.get(who, ""), e.ts.isoformat(timespec="minutes"))
    outcomes_synced = bool(syncs or totals or any(e.type in _OUTCOME_EVENTS for e in events))
    sources = {
        "state": st is not None,
        "events": events_dir is not None,
        "runs": bool(runs),
        "learnings": learnings_dir is not None,
        "outcomes": outcomes_synced,
        "connects": bool(totals),
    }

    return {
        "generated": now.isoformat(timespec="minutes"),
        "funnel": funnel,
        "status": tracking.counts(opps),
        "by_lane": _group(runs, "lane"),
        "by_identity": _group(runs, "identity"),
        "backlog": backlog,
        "archived": dict(archived),
        "per_profile": {k: dict(v) for k, v in sorted(per_profile.items())},
        "learnings": learnings,
        "connects": totals,
        "anomalies": sum(len(o.anomalies) for o in opps.values()),
        "sources": sources,
        "last_sync": dict(sorted(last_sync.items())),
    }


# --------------------------------------------------------------------------- rendering

CSS = """
:root{--bg:#fff;--fg:#1b1f24;--mut:#5b6570;--bar:#3b6fd8;--bar2:#9bb5ea;--line:#e3e7ec;--warn:#b45309}
@media (prefers-color-scheme:dark){:root{--bg:#121417;--fg:#e8eaed;--mut:#9aa3ad;--bar:#6f9cf2;--bar2:#3a4f7a;--line:#2a2f36;--warn:#f59e0b}}
body{background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;margin:0;padding:24px;max-width:1080px}
h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:28px 0 8px}
.mut{color:var(--mut)}table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid var(--line);padding:4px 8px;text-align:right}td:first-child,th:first-child{text-align:left}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:20px}
.kpi{display:flex;gap:24px;flex-wrap:wrap}.kpi div{min-width:110px}.kpi b{display:block;font-size:22px}
.warn{color:var(--warn)}
"""


def _e(v) -> str:
    return html.escape("" if v is None else str(v))


def _bars(rows: list[tuple[str, float]], width: int = 520, unit: str = "") -> str:
    if not rows:
        return '<p class="mut">Sin datos.</p>'
    h, gap, label_w = 20, 6, 120
    top = max(v for _, v in rows) or 1
    out = [f'<svg role="img" width="{width}" height="{len(rows) * (h + gap)}" viewBox="0 0 {width} {len(rows) * (h + gap)}">']
    for i, (label, v) in enumerate(rows):
        y = i * (h + gap)
        w = (width - label_w - 70) * (v / top)
        out.append(f'<text x="0" y="{y + 14}" fill="currentColor" font-size="12">{_e(label)}</text>')
        out.append(f'<rect x="{label_w}" y="{y}" width="{max(w, 1):.1f}" height="{h}" rx="3" fill="var(--bar)"/>')
        out.append(f'<text x="{label_w + w + 6:.1f}" y="{y + 14}" fill="currentColor" font-size="12">{v:,.0f}{unit}</text>')
    out.append("</svg>")
    return "".join(out)


def _table(rows: list[dict], cols: list[tuple[str, str]]) -> str:
    if not rows:
        return '<p class="mut">Sin datos.</p>'
    head = "".join(f"<th>{_e(t)}</th>" for _, t in cols)
    body = []
    for r in rows:
        cells = []
        for k, _ in cols:
            v = r.get(k)
            if isinstance(v, float):
                v = f"{v:.0%}" if k == "rate" else f"{v:.1f}"
            cells.append(f"<td>{_e(v if v is not None else '—')}</td>")
        body.append("<tr>" + "".join(cells) + "</tr>")
    return f"<table><tr>{head}</tr>{''.join(body)}</table>"


def _known(data: dict, stage: str) -> bool:
    src = data.get("sources") or {}
    if stage in POST_PUBLICATION:
        return bool(src.get("outcomes"))
    return bool(src.get("state") or src.get("runs"))


def render(data: dict) -> str:
    f = data["funnel"]
    src = data.get("sources") or {}

    def kpi(k: str) -> str:
        if _known(data, k):
            return f"<div><b>{_e(f[k])}</b><span class='mut'>{_e(k)}</span></div>"
        return f"<div title='{UNSYNCED}'><b class='mut'>—</b><span class='mut'>{_e(k)} · {UNSYNCED}</span></div>"
    kpis = "".join(kpi(k) for k in FUNNEL)
    funnel = _bars([(k, f[k]) for k in FUNNEL if _known(data, k)])
    if not src.get("outcomes"):
        funnel += ('<p class="mut">Enviadas, vistas, entrevistas y ganadas: <b>sin datos sincronizados</b> '
                   '(ningún titular ha sincronizado aún sus propuestas; no significa cero actividad).</p>')
    elif data.get("last_sync"):
        funnel += '<p class="mut">Última sincronización: ' + " · ".join(
            f"{_e(k)} {_e(v)}" for k, v in data["last_sync"].items()) + "</p>"
    lanes = _table(data["by_lane"], [("key", "carril"), ("jobs", "jobs"), ("pass", "pasan"), ("rate", "tasa"),
                                     ("median_age_h", "edad mediana (h)")])
    idents = _table(data["by_identity"], [("key", "identidad"), ("jobs", "jobs"), ("pass", "pasan"),
                                          ("rate", "tasa"), ("median_age_h", "edad mediana (h)")])
    backlog = data["backlog"]
    ages = [b["age_days"] for b in backlog if b["age_days"] is not None]
    backlog_summary = (f"{len(backlog)} fichas pendientes · edad mediana {statistics.median(ages):.1f} días · "
                       f"máxima {max(ages):.1f} días") if ages else "Sin fichas pendientes."
    backlog_tbl = "" if not backlog else _table(backlog[:15], [("job", "job"), ("stage", "etapa"), ("lane", "carril"),
                                        ("assignee", "responsable"), ("age_days", "días"), ("queued_runs", "corridas en cola")])
    if data["archived"]:
        archived = _bars(sorted(data["archived"].items(), key=lambda kv: -kv[1]))
    elif src.get("state"):
        archived = '<p class="mut">0 archivadas.</p>'
    else:
        archived = f'<p class="mut">{UNSYNCED} (no se leyó el estado).</p>'
    profiles = _table([{"key": k, "announced": 0, "published": 0, "archived": 0, "queued": 0, **v}
                       for k, v in data["per_profile"].items()],
                      [("key", "persona"), ("announced", "anunciadas"), ("published", "publicadas"),
                       ("archived", "archivadas"), ("queued", "en cola")])
    status = _bars(list(data["status"].items())) if data["status"] else (
        '<p class="mut">0 oportunidades.</p>' if src.get("state") or src.get("events") else f'<p class="mut">{UNSYNCED}.</p>')
    if data["learnings"] and any(data["learnings"].values()):
        learn = _bars(list(data["learnings"].items()))
    elif src.get("learnings"):
        learn = '<p class="mut">0 aprendizajes registrados.</p>'
    else:
        learn = f'<p class="mut">{UNSYNCED} (no hay directorio de aprendizajes).</p>'
    conn_rows = [{"key": k, **v} for k, v in data["connects"].items()]
    connects = _table(conn_rows, [("key", "perfil"), ("proposals", "propuestas"), ("connects", "Connects"),
                                  ("viewed", "vistas"), ("interview", "entrevistas"), ("won", "ganadas")]) \
        if conn_rows else ('<p class="mut">Connects: <b>sin datos sincronizados</b> (cada titular decide exportar '
                           'sus totales; no significa cero gasto).</p>')
    labels = {"state": "estado del radar", "events": "registro de eventos", "runs": "corridas puntuadas",
              "learnings": "aprendizajes", "outcomes": "resultados de propuestas (sincronización de titulares)",
              "connects": "totales de Connects"}
    sources = "<ul>" + "".join(
        f"<li>{_e(labels[k])}: {'leído' if v else '<b>' + UNSYNCED + '</b>'}</li>" for k, v in src.items()) + "</ul>"
    anomalies = (f'<p class="warn">{data["anomalies"]} transición(es) inválidas registradas como anomalía.</p>'
                 if data["anomalies"] else "")
    return f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Morfe Radar · Inteligencia comercial</title><style>{CSS}</style></head><body>
<h1>Radar · Inteligencia comercial</h1>
<p class="mut">Generado {_e(data['generated'])} UTC · solo datos compartidos (clase S), sin texto de clientes.</p>
<div class="kpi">{kpis}</div>
<h2>Embudo</h2>{funnel}
<div class="grid"><div><h2>Por carril</h2>{lanes}</div><div><h2>Por identidad</h2>{idents}</div></div>
<h2>Backlog</h2><p>{_e(backlog_summary)}</p>{backlog_tbl}
<div class="grid"><div><h2>Estado de oportunidades</h2>{status}{anomalies}</div>
<div><h2>Archivadas (reversible)</h2>{archived}</div></div>
<div class="grid"><div><h2>Por persona</h2>{profiles}</div><div><h2>Connects</h2>{connects}</div></div>
<h2>Aprendizaje (escalera epistémica)</h2>{learn}
<h2>Fuentes de datos</h2>{sources}
</body></html>
"""


def build(out: str | Path, **kw) -> Path:
    from .store import atomic_write
    out = Path(out)
    atomic_write(out, render(collect(**kw)))
    return out
