"""Slack notification through an incoming webhook (no SDK, no API cost)."""

from __future__ import annotations

import json
import os
import urllib.request

from .config import Config
from .lint import LintResult
from .models import ScoredJob


def build_message(sj: ScoredJob, cfg: Config, brief_url: str | None, lint: LintResult | None,
                  stage: str = "ready") -> dict:
    """stage: 'announce' (job found, proposal coming), 'ready' (proposal drafted and linted) or
    'review' (policy verdict review: a person decides; no brief, nothing is drafted)."""
    person = cfg.profiles.people[sj.assignee]
    ident = next(i for i in cfg.profiles.identities if i.id == sj.identity)
    mention = f"<@{person.slack_id}>" if person.slack_id else f"@{person.name}"
    j = sj.job
    budget = f"${j.budget_fixed:,.0f} fijo" if j.budget_fixed else (
        f"${j.rate_min or '?'}–{j.rate_max or '?'}/h" if (j.rate_min or j.rate_max) else "sin presupuesto")
    if stage == "announce":
        status, who = "📝 propuesta en camino", f"para {person.name}"
    elif stage == "review":
        mode = sj.policy.lane_mode if sj.policy else "core"
        status = "🔍 para revisión" + (" · carril exploratorio" if mode == "exploratory" else "")
        who = mention
    else:
        status = "✅ propuesta lista para revisar" if lint and lint.ok else "⚠️ propuesta en revisión manual"
        who = mention
    lines = [
        f"{who} *{sj.score:.0f}/100* · P {sj.probability:.0%} · {sj.primary_lane} · {status}",
        f"*<{j.url}|{j.title}>*",
        f"{j.client.country or '?'} · {budget} · {j.activity.proposals if j.activity.proposals is not None else j.activity.proposals_tier} propuestas · "
        f"gasto cliente ${j.client.total_spent or 0:,.0f} · hire rate {j.client.hire_rate if j.client.hire_rate is not None else '?'}%",
        f"Enviar desde: *{ident.label}* · modo {sj.mode} · análogo `{sj.analog_id}`",
    ]
    if stage == "review" and sj.policy:
        lines.append("Por qué revisión: " + "; ".join(r.split(": ", 1)[-1] for r in sj.policy.reasons
                                                    if r.startswith(("review", "unknown")))[:300])
        lines.append("Reacciona ✅ seguir · ❌ descartar · 👀 vigilar · 🔍 investigar")
    if sj.warnings:
        lines.append("Alertas: " + "; ".join(sj.warnings))
    if stage != "announce" and lint and not lint.ok:
        lines.append("Lint: " + "; ".join(lint.errors[:4]))
    if brief_url:
        lines.append(f"<{brief_url}|Abrir el MD de la propuesta>" if stage != "announce"
                     else f"<{brief_url}|Ver el brief>")
    text = "\n".join(lines)
    return {"text": text, "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]}


SLACK_SECTION_MAX = 2900                 # Slack refuses section text over 3000 characters
SLACK_MAX_BLOCKS = 48                    # and messages over 50 blocks


def _chunks(text: str, size: int = SLACK_SECTION_MAX) -> list[str]:
    """Split on paragraph, then line, then hard boundaries so no chunk exceeds ``size``."""
    out, cur = [], ""
    for para in text.split("\n"):
        while len(para) > size:
            if cur:
                out.append(cur)
                cur = ""
            out.append(para[:size])
            para = para[size:]
        if len(cur) + len(para) + 1 > size:
            out.append(cur)
            cur = para
        else:
            cur = f"{cur}\n{para}" if cur else para
    if cur:
        out.append(cur)
    return [c for c in out if c.strip()]


def build_detail(sj: ScoredJob, translation: str, analysis: str, brief_url: str | None = None) -> dict:
    """The full posting in Spanish and its analysis, for a brief that passed the filter. Goes in the
    alert's thread with the bot, or as the next message with the webhook."""
    blocks: list[dict] = [{"type": "header", "text": {"type": "plain_text", "text": "Publicación completa en español"}}]
    blocks += [{"type": "section", "text": {"type": "mrkdwn", "text": c}} for c in _chunks(translation)]
    blocks += [{"type": "divider"},
               {"type": "header", "text": {"type": "plain_text", "text": "Análisis"}}]
    blocks += [{"type": "section", "text": {"type": "mrkdwn", "text": c}} for c in _chunks(analysis)]
    if len(blocks) > SLACK_MAX_BLOCKS:
        blocks = blocks[:SLACK_MAX_BLOCKS - 1]
        more = f"<{brief_url}|el brief>" if brief_url else "el brief"
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"Texto recortado: completo en {more}."}]})
    title = sj.job.title[:150]
    return {"text": f"Detalle en español · {title}", "blocks": blocks}


def build_review_digest(items: list[ScoredJob], cfg: Config) -> dict:
    """One Slack message for several review items: a line each, people tagged once."""
    tags = []
    for sj in items:
        person = cfg.profiles.people[sj.assignee]
        tag = f"<@{person.slack_id}>" if person.slack_id else f"@{person.name}"
        if tag not in tags:
            tags.append(tag)
    lines = [f"{' '.join(tags)} 🔍 *{len(items)} oportunidades para revisión* (sin ficha ni borrador; decide una persona)"]
    for n, sj in enumerate(items, 1):
        j = sj.job
        budget = f"${j.budget_fixed:,.0f} fijo" if j.budget_fixed else (
            f"${j.rate_min or '?'}–{j.rate_max or '?'}/h" if (j.rate_min or j.rate_max) else "sin presupuesto")
        mode = " · exploratorio" if sj.policy and sj.policy.lane_mode == "exploratory" else ""
        why = "; ".join(r.split(": ", 1)[-1] for r in (sj.policy.reasons if sj.policy else [])
                        if r.startswith(("review", "unknown")))[:160]
        ident = next(i for i in cfg.profiles.identities if i.id == sj.identity)
        lines.append(f"{n}. *{sj.score:.0f}* · {sj.primary_lane}{mode} · {budget} · <{j.url}|{j.title}>\n"
                     f"    {ident.label} · {why}")
    lines.append("Responde en hilo con el número: ✅ seguir · ❌ descartar · 👀 vigilar · 🔍 investigar")
    text = "\n".join(lines)
    return {"text": text, "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]}


def post(payload: dict, webhook_url: str | None = None, timeout: float = 15.0) -> None:
    url = webhook_url or os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        raise RuntimeError("SLACK_WEBHOOK_URL is not set")
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Slack returned {resp.status}")
