"""Command line interface. Every step reads and writes plain files in a run directory:

  inbox/<run>/raw/*.json      raw Upwork MCP responses saved by the fetch agent
  inbox/<run>/jobs.json       normalized jobs              (radar ingest)
  inbox/<run>/shortlist.json  ids worth a `get` call       (radar shortlist)
  inbox/<run>/scored.json     scored + routed jobs         (radar score)
  inbox/<run>/briefs.json     job id -> brief path         (radar brief)
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import typer

from . import outcome as outcome_mod
from .brief import detail_sections, read_front_matter, unfilled, write_brief
from .config import load_config
from .ingest import failed_files, ingest_dir
from .lint import lint_many
from .models import Job, ScoredJob
from .notify import build_detail, build_message, build_review_digest, post
from .slackbot import redact
from .score import rank_key, score_all
from . import quota
from . import reposts as repostmod
from .state import State

app = typer.Typer(add_completion=False, help="Deterministic Upwork triage and proposal pipeline.")

ConfigOpt = typer.Option(os.environ.get("RADAR_CONFIG", "config"), "--config", "-c", help="Config directory")
StateOpt = typer.Option(os.environ.get("RADAR_STATE", "state/seen.json"), "--state", help="State file")


def _jobs(run: Path) -> list[Job]:
    return [Job(**j) for j in json.loads((run / "jobs.json").read_text(encoding="utf-8"))]


def _scored(run: Path) -> list[ScoredJob]:
    return [ScoredJob(**s) for s in json.loads((run / "scored.json").read_text(encoding="utf-8"))]


def _dump(path: Path, items) -> None:
    path.write_text(json.dumps([i.model_dump(mode="json") for i in items], indent=2, ensure_ascii=False),
                    encoding="utf-8")


def _table(scored: list[ScoredJob], limit: int = 40) -> None:
    for s in scored[:limit]:
        mark = "PASS" if s.passes else ("KO  " if s.knockouts else "low ")
        why = "; ".join(s.knockouts) if s.knockouts else f"{s.primary_lane} → {s.identity} @{s.assignee}"
        typer.echo(f"{mark} {s.score:5.1f}  P{s.probability:5.1%}  {s.job.id}  {s.job.title[:60]:60}  {why}")


@app.command("new-run")
def new_run(inbox: str = typer.Option("inbox", help="Inbox directory")) -> None:
    """Create inbox/<UTC timestamp>/raw and print its run directory."""
    run = Path(inbox) / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    (run / "raw").mkdir(parents=True, exist_ok=True)
    typer.echo(str(run))


@app.command()
def searches(config: str = ConfigOpt) -> None:
    """Print the searches the fetch agent must run, as JSON."""
    typer.echo(json.dumps(load_config(config).searches, indent=2, ensure_ascii=False))


@app.command()
def ingest(run: Path) -> None:
    """Normalize raw MCP responses in RUN/raw into RUN/jobs.json."""
    jobs = ingest_dir(run / "raw")
    _dump(run / "jobs.json", jobs)
    typer.echo(f"{len(jobs)} jobs ({sum(j.has_details for j in jobs)} con detalle)")
    failed = failed_files(run / "raw")
    for name, code, retry in failed:
        typer.echo(f"RETRY {name} {code}" + (f" (esperar {retry:g}s)" if retry else ""))
    if failed:
        typer.echo(f"{len(failed)} respuesta(s) con error: repite esas llamadas y vuelve a correr `radar ingest`")


@app.command()
def shortlist(run: Path, config: str = ConfigOpt, state: str = StateOpt) -> None:
    """List job ids that deserve a find_jobs `get`: best first, capped at `shortlist_limit`."""
    cfg = load_config(config)
    st = State(state)
    w = cfg.weights
    candidates = [s for s in score_all(_jobs(run), cfg, history=st.clients)
                  if not st.is_seen(s.job.id) and not s.knockouts and not s.job.has_details
                  and s.score >= w.notify_threshold - w.shortlist_margin]
    candidates.sort(key=lambda s: -rank_key(s, cfg))
    ids = [s.job.id for s in candidates[:w.shortlist_limit]]
    (run / "shortlist.json").write_text(json.dumps(ids, indent=2), encoding="utf-8")
    typer.echo(json.dumps(ids))


@app.command()
def score(run: Path, config: str = ConfigOpt, state: str = StateOpt) -> None:
    """Score and route RUN/jobs.json into RUN/scored.json."""
    cfg = load_config(config)
    st = State(state)
    scored = [s for s in score_all(_jobs(run), cfg, history=st.clients) if not st.is_seen(s.job.id)]
    for note in repostmod.dedupe(scored, st, quota._block):   # no second alert for the same need
        typer.echo(f"REPOST {note}")
    for note in quota.apply(scored, st, cfg):       # daily / monthly caps, counted from alerts really sent
        typer.echo(f"TOPE {note}")
    scored.sort(key=lambda s: (not s.passes, bool(s.knockouts), -rank_key(s, cfg)))
    _dump(run / "scored.json", scored)
    _table(scored)
    typer.echo(f"\n{sum(s.passes for s in scored)} pasan el umbral de {cfg.weights.notify_threshold:g}")


@app.command()
def brief(run: Path, out: Path = typer.Option(Path("proposals"), help="Proposals directory"),
          config: str = ConfigOpt) -> None:
    """Write a Markdown brief for every passing job; print the paths."""
    cfg = load_config(config)
    paths = {}
    best = sorted((s for s in _scored(run) if s.passes), key=lambda s: -rank_key(s, cfg))
    for s in best[:cfg.weights.max_briefs]:
        paths[s.job.id] = str(write_brief(s, cfg, out))
    (run / "briefs.json").write_text(json.dumps(paths, indent=2), encoding="utf-8")
    for p in paths.values():
        typer.echo(p)


@app.command()
def lint(paths: list[Path], config: str = ConfigOpt, state: str = StateOpt) -> None:
    """Check drafted briefs against the proposal rules. Exit code 1 on any error."""
    cfg = load_config(config)
    hooks = State(state).hooks_today()
    bad = 0
    for p, r in lint_many(paths, cfg, hooks).items():
        typer.echo(f"{'OK ' if r.ok else 'ERR'} {p}")
        for e in r.errors:
            typer.echo(f"    error: {e}")
        for w in r.warnings:
            typer.echo(f"    aviso: {w}")
        bad += not r.ok
    raise typer.Exit(1 if bad else 0)


def _sender(cfg, st):
    """How one job's alert reaches Slack. With ``features.slack_bot`` on and SLACK_BOT_TOKEN +
    SLACK_CHANNEL_ID set, through the bot: one message per job, edited in place at later stages,
    whose reactions ``radar slack sync-reactions`` reads back. Otherwise the incoming webhook."""
    if cfg.features.slack_bot and os.environ.get("SLACK_BOT_TOKEN") and os.environ.get("SLACK_CHANNEL_ID"):
        from .slackbot import SlackClient, UrllibTransport
        bot = SlackClient(UrllibTransport(), os.environ["SLACK_CHANNEL_ID"])
        return lambda job_id, msg: bot.post_or_update(job_id, msg["text"], msg.get("blocks"), st)
    return lambda job_id, msg: post(msg)


def _detail_sender(cfg, st):
    """The detail goes in the alert's thread through the bot, or as the next webhook message."""
    if cfg.features.slack_bot and os.environ.get("SLACK_BOT_TOKEN") and os.environ.get("SLACK_CHANNEL_ID"):
        from .slackbot import SlackClient, UrllibTransport
        bot = SlackClient(UrllibTransport(), os.environ["SLACK_CHANNEL_ID"])

        def send(job_id, msg):
            info = st.seen.get(job_id) or {}
            payload = {"channel": info.get("slack_channel") or bot.channel, **msg}
            if info.get("slack_ts"):
                payload["thread_ts"] = info["slack_ts"]
            bot._call("chat.postMessage", payload)
        return send
    return lambda job_id, msg: post(msg)


@app.command()
def notify(run: Path, config: str = ConfigOpt, state: str = StateOpt,
           base_url: str = typer.Option("", envvar="RADAR_BRIEF_BASE_URL",
                                        help="URL prefix for brief links, e.g. https://github.com/o/r/blob/main"),
           dry_run: bool = typer.Option(False, "--dry-run", help="Print messages instead of posting")) -> None:
    """Post every brief of RUN to Slack, mark jobs as seen, record hook types.

    Idempotent: each job goes through the outbox (pending -> sent | uncertain) and the
    state is saved after every message, so a crash or a retry never posts twice.
    """
    cfg = load_config(config)
    briefs = json.loads((run / "briefs.json").read_text(encoding="utf-8")) if (run / "briefs.json").exists() else {}
    by_id = {s.job.id: s for s in _scored(run)}
    sent = uncertain = 0
    with State.open(state) as st:
        send = _sender(cfg, st)
        send_detail = _detail_sender(cfg, st)
        lints = lint_many(list(briefs.values()), cfg, st.hooks_today()) if briefs else {}
        for job_id, path in briefs.items():
            if st.is_seen(job_id) or job_id not in by_id or st.outbox(job_id) in ("pending", "uncertain"):
                continue
            sj = by_id[job_id]
            r = lints[str(path)]
            body = Path(path).read_text(encoding="utf-8")
            fm, _ = read_front_matter(body)
            url = f"{base_url.rstrip('/')}/{path}" if base_url else None
            drafted = not unfilled(body)
            msg = build_message(sj, cfg, url, r, stage="ready" if drafted else "announce")
            detail = detail_sections(body) if cfg.features.slack_detail else None
            if detail and drafted and not cfg.features.auto_draft:
                # drafting is off: a brief whose proposal blocks were filled is not posted in detail
                typer.echo(f"BLOQUEADO detalle {job_id}: los bloques de la propuesta no están vacíos")
                detail = None
            elif cfg.features.slack_detail and not detail:
                typer.echo(f"SIN DETALLE {job_id}: faltan la traducción o el análisis en el brief")
            dmsg = build_detail(sj, *detail, brief_url=url) if detail else None
            if dry_run:
                typer.echo(msg["text"] + "\n---")
                if dmsg:
                    typer.echo(dmsg["text"] + f" ({len(dmsg['blocks'])} bloques)\n---")
                sent += 1
                continue
            st.outbox_begin(job_id, "notify")
            st.save()                          # the intent is durable before the side effect
            try:
                send(job_id, msg)
                ok = True
            except Exception as exc:           # network errors: we cannot know if Slack got it
                ok = False
                typer.echo(f"UNCERTAIN {job_id}: {redact(exc)}")
            st.outbox_done(job_id, ok)
            if ok and dmsg:
                try:
                    send_detail(job_id, dmsg)
                    st.mark(job_id, detail_sent=True)
                except Exception as exc:       # the alert is out; the detail is not retried (no double post)
                    st.mark(job_id, detail_sent=False)
                    typer.echo(f"DETALLE NO ENVIADO {job_id}: {redact(exc)}")
            quota.record(st, sj, cfg, "brief")    # uncertain posts count too: caps never overflow
            st.mark(job_id, notified=ok, score=sj.score, probability=sj.probability, lane=sj.primary_lane,
                    identity=sj.identity, assignee=sj.assignee, lint_ok=r.ok, brief=str(path), run=str(run),
                    stage=("published" if drafted else "announced") if ok else "uncertain")
            if ok and drafted and fm.get("hook_type"):
                st.use_hook(fm["hook_type"])
            st.save()
            sent += ok
            uncertain += not ok
        # review alerts (policy verdicts only): no brief, no draft; a human decides
        reviews = [s for s in by_id.values() if s.policy is not None and s.policy.verdict == "review"
                   and not st.is_seen(s.job.id) and st.outbox(s.job.id) not in ("pending", "uncertain")]
        batch = sorted(reviews, key=lambda s: -rank_key(s, cfg))[:cfg.weights.max_review_alerts]
        # several review items in one run go out as ONE digest message (Slack is not flooded)
        groups = [batch] if len(batch) >= cfg.weights.review_digest_min else [[x] for x in batch]
        for group in groups:
            msg = (build_review_digest(group, cfg) if len(group) > 1
                   else build_message(group[0], cfg, None, None, stage="review"))
            if dry_run:
                typer.echo(msg["text"] + "\n---")
                continue
            for sj in group:
                st.outbox_begin(sj.job.id, "review")
            st.save()
            try:
                if len(group) == 1:
                    send(group[0].job.id, msg)  # one job: reactable through the bot when it is on
                else:
                    post(msg)                   # a digest stays on the webhook: one reaction, several jobs
                ok = True
            except Exception as exc:
                ok = False
                typer.echo(f"UNCERTAIN revisión {', '.join(x.job.id for x in group)}: {redact(exc)}")
            for sj in group:
                st.outbox_done(sj.job.id, ok)
                st.mark(sj.job.id, notified=ok, score=sj.score, lane=sj.primary_lane, identity=sj.identity,
                        assignee=sj.assignee, run=str(run), stage="review_alerted" if ok else "uncertain",
                        verdict="review", policy_version=sj.policy.policy_version,
                        digest=len(group) > 1)
                quota.record(st, sj, cfg, "review")
            st.save()
            sent += ok
            uncertain += not ok
        if not dry_run:
            for s in by_id.values():        # cross-run repost registry: every job this run scored
                repostmod.register(st.clients, s.job, run=str(run))
            repostmod.prune(st.clients)
            for s in by_id.values():
                if st.is_seen(s.job.id):
                    continue
                if s.passes and s.job.id not in briefs:
                    st.queue(s.job.id, run=str(run), score=s.score)     # passing, over this run's brief budget
                elif not s.passes and s.job.has_details:
                    # jobs scored but not passing are remembered too, so they are not re-scored forever
                    st.mark(s.job.id, notified=False, score=s.score, knockouts=s.knockouts)
    typer.echo(f"{sent} notificaciones {'(dry-run)' if dry_run else 'enviadas'}"
               + (f", {uncertain} inciertas (revisar en Slack antes de reintentar)" if uncertain else ""))


@app.command()
def pending(state: str = StateOpt) -> None:
    """Briefs announced in Slack whose proposal has not been written and published yet."""
    st = State(state)
    for job_id, info in sorted(st.seen.items(), key=lambda kv: -(kv[1].get("score") or 0)):
        if info.get("stage") == "announced" and info.get("brief") and Path(info["brief"]).exists():
            typer.echo(info["brief"])


@app.command()
def publish(paths: list[Path], config: str = ConfigOpt, state: str = StateOpt,
            base_url: str = typer.Option("", envvar="RADAR_BRIEF_BASE_URL"),
            dry_run: bool = typer.Option(False, "--dry-run")) -> None:
    """Lint drafted briefs and post the finished proposal to Slack, tagging the sender."""
    cfg = load_config(config)
    st = State(state)
    by_brief = {info.get("brief"): (jid, info) for jid, info in st.seen.items() if info.get("brief")}
    # compare against every other brief of the same days, so templates are caught across runs
    days = {p.parent for p in paths}
    others = [q for d in days for q in d.glob("*.md") if q not in paths]
    lints = lint_many([*paths, *others], cfg, st.hooks_today())
    done = 0
    for p in paths:
        key = str(p)
        if key not in by_brief:
            typer.echo(f"SKIP {p}: no está en el estado (¿lo anunció `radar notify`?)")
            continue
        jid, info = by_brief[key]
        scored = {s.job.id: s for s in _scored(Path(info["run"]))}
        sj = scored[jid]
        r = lints[key]
        fm, _ = read_front_matter(p.read_text(encoding="utf-8"))
        url = f"{base_url.rstrip('/')}/{p}" if base_url else None
        msg = build_message(sj, cfg, url, r, stage="ready")
        if dry_run:
            typer.echo(msg["text"] + "\n---")
            continue
        post(msg)
        st.mark(jid, stage="published", lint_ok=r.ok)
        if fm.get("hook_type"):
            st.use_hook(fm["hook_type"])
        done += 1
    if not dry_run:
        st.save()
    typer.echo(f"{done} propuesta(s) publicadas")


@app.command()
def run(run_dir: Path, config: str = ConfigOpt, state: str = StateOpt) -> None:
    """Dry pipeline for local checks: ingest + score + table, no Slack."""
    ingest(run_dir)
    score(run_dir, config, state)


@app.command("replay")
def replay_cmd(inbox: Path = typer.Argument(Path("inbox")), config: str = ConfigOpt,
               out: Path = typer.Option(None, help="Write the full replay as JSON"),
               golden: Path = typer.Option(None, help="Compare against a stored replay; exit 1 on any diff"),
               drift: bool = typer.Option(False, help="Also compare with what each run decided at the time")) -> None:
    """Re-score every stored run with the clock frozen at the run's own time (--now-from-run)."""
    from . import replay as rp
    cfg = load_config(config)
    result = rp.replay(inbox, cfg)
    typer.echo(json.dumps(rp.summary(result)))
    if out:
        out.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")
    if drift:
        d = rp.stored_vs_replay(inbox, cfg)
        typer.echo(f"drift vs stored decisions: {d['agree']} agree, {d['disagree']} differ")
    if golden:
        diffs = rp.diff(json.loads(golden.read_text(encoding="utf-8")), result)
        for x in diffs[:30]:
            typer.echo(f"DIFF {x['run']} {x['job']} {x['field']}: {x['a']} -> {x['b']}")
        typer.echo(f"{len(diffs)} diferencias contra {golden}")
        raise typer.Exit(1 if diffs else 0)


@app.command("outcome")
def outcome_cmd(job_id: str, result: str = typer.Argument(..., help="|".join(outcome_mod.OUTCOMES)),
                note: str = "", state: str = StateOpt,
                path: str = typer.Option("state/outcomes.csv", help="Outcomes CSV")) -> None:
    """Record what happened with a proposal (used to calibrate the weights)."""
    info = State(state).seen.get(job_id, {})
    outcome_mod.record(path, job_id, result, identity=info.get("identity", ""), lane=info.get("lane", ""),
                       score=info.get("score"), probability=info.get("probability"), note=note)
    typer.echo(f"{job_id}: {result}")


@app.command()
def report(path: str = typer.Option("state/outcomes.csv", help="Outcomes CSV")) -> None:
    """Predicted vs actual hire rate by score bucket."""
    data = outcome_mod.report(path)
    if not data:
        typer.echo("Sin resultados todavía.")
    for bucket, s in data.items():
        typer.echo(f"{bucket:>7}: enviadas {s['sent']:3}  entrevistas {s['interview']:3}  ganadas {s['won']:3}  "
                   f"predicho {s['predicted']:.0%}  real {s['actual']:.0%}")


from .commands import register_all  # noqa: E402  (plugins add their commands to `app`)

register_all(app)

if __name__ == "__main__":
    app()
