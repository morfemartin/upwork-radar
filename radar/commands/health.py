"""`radar health beat|check|workflow`."""

from __future__ import annotations

import json
from pathlib import Path

import typer


def register(app: typer.Typer) -> None:
    health = typer.Typer(help="Heartbeat and external dead-man's switch.")

    @health.command("beat")
    def beat_cmd(out: Path = typer.Option(Path("health/heartbeat.json")), stage: str = typer.Option(...),
                 run: str = typer.Option(None), counts: str = typer.Option("{}", help="JSON object")) -> None:
        """Record that a pipeline stage just ran."""
        from ..health import beat
        d = beat(out, stage, run, json.loads(counts))
        typer.echo(f"heartbeat {d['stage']} {d['ts']}")

    @health.command("check")
    def check_cmd(file: Path = typer.Option(Path("health/heartbeat.json")),
                  max_age_hours: float = typer.Option(6.0)) -> None:
        """Exit 1 (and alert via RADAR_OPS_WEBHOOK if set) when the heartbeat is stale or missing."""
        from ..health import alert, check
        ok, msg = check(file, max_age_hours)
        typer.echo(msg)
        if not ok:
            sent = alert(msg)
            typer.echo("alerta enviada" if sent else "sin RADAR_OPS_WEBHOOK: alerta no enviada")
            raise typer.Exit(1)

    @health.command("workflow")
    def workflow_cmd(engine_ref: str = typer.Option("v2.0.0"), max_age_hours: float = typer.Option(6.0)) -> None:
        """Print the GitHub Actions workflow for the ops repo (dead-man's switch)."""
        from ..health import workflow_yaml
        typer.echo(workflow_yaml(engine_ref, max_age_hours), nl=False)

    app.add_typer(health, name="health")
