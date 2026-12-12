"""`radar slack sync-reactions`: read decisions (reactions) back from Slack into events."""

from __future__ import annotations

import os
from pathlib import Path

import typer

ConfigOpt = typer.Option(os.environ.get("RADAR_CONFIG", "config"), "--config", "-c", help="Config directory")
StateOpt = typer.Option(os.environ.get("RADAR_STATE", "state/seen.json"), "--state", help="State file")


def register(app: typer.Typer) -> None:
    slack = typer.Typer(help="Slack Intelligence: one updatable alert per job, decisions by reaction.")

    @slack.command("sync-reactions")
    def sync_reactions(events: Path = typer.Option(Path("events"), help="Shared event log directory"),
                       state: str = StateOpt, config: str = ConfigOpt,
                       channel: str = typer.Option("", envvar="SLACK_CHANNEL_ID"),
                       fixtures: Path = typer.Option(None, hidden=True, help="Use JSON fixtures (tests)"),
                       dry_run: bool = typer.Option(False, "--dry-run")) -> None:
        """Poll reactions on every alert we sent and append decision events (idempotent)."""
        from ..config import load_config
        from ..events import EventLog
        from ..slackbot import FakeTransport, SlackClient, UrllibTransport, poll_reactions, redact
        from ..state import State

        cfg = load_config(config)
        if not cfg.features.slack_bot and not dry_run:
            typer.echo("slack_bot está apagado (features.yaml): usa --dry-run o actívalo por PR")
            raise typer.Exit(2)
        transport = FakeTransport.from_dir(fixtures) if fixtures else UrllibTransport()
        if not fixtures and not transport:
            typer.echo("sin SLACK_BOT_TOKEN: las decisiones por reacción requieren el bot (el webhook solo publica)")
            raise typer.Exit(2)
        st = State(state)
        msgs = {jid: (info.get("slack_channel") or channel, info["slack_ts"])
                for jid, info in st.seen.items() if info.get("slack_ts")}
        people = {p.slack_id: key for key, p in cfg.profiles.people.items() if p.slack_id}
        try:
            evs = poll_reactions(SlackClient(transport, channel), msgs, people)
        except Exception as exc:
            typer.echo(f"error: {redact(exc)}")
            raise typer.Exit(1)
        for e in evs:
            typer.echo(f"{e.type} {e.job_id} {e.profile or e.payload['slack_user']}")
        if dry_run:
            typer.echo(f"{len(evs)} decisiones (dry-run, no se escribió nada)")
            return
        n = EventLog(events).append(evs)
        typer.echo(f"{n} decisiones nuevas de {len(evs)} leídas")

    app.add_typer(slack, name="slack")
