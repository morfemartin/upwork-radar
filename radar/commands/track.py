"""Opportunity tracking commands: status, legacy import, reversible archive."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import typer

from .. import tracking
from ..events import EventLog
from ..state import State

STATE = os.environ.get("RADAR_STATE", "state/seen.json")
OUTCOMES = "state/outcomes.csv"


def register(app: typer.Typer) -> None:
    track = typer.Typer(help="Seguimiento de oportunidades (estado derivado de state + eventos).")
    app.add_typer(track, name="track")

    @track.command("status")
    def status(state: str = typer.Option(STATE, "--state"),
               events: Path = typer.Option(None, "--events", help="Directorio de eventos"),
               outcomes: Path = typer.Option(None, "--outcomes", help="outcomes.csv heredado")) -> None:
        """Cuántas oportunidades hay en cada estado, y anomalías de transición."""
        st = State(state)
        evs = list(EventLog(events).read()) if events else []
        if outcomes:
            evs += tracking.import_legacy(_empty_state(), outcomes)
        opps = tracking.derive(st, evs)
        for k, v in tracking.counts(opps).items():
            typer.echo(f"{k:>10}: {v}")
        anomalies = [(o.job_id, a) for o in opps.values() for a in o.anomalies]
        flagged = [o.job_id for o in opps.values() if o.flags]
        if flagged:
            typer.echo(f"{len(flagged)} con notificación de Slack incierta")
        for jid, a in anomalies[:20]:
            typer.echo(f"ANOMALÍA {jid}: {a}")

    @track.command("import-legacy")
    def import_legacy(state: str = typer.Option(STATE, "--state"),
                      outcomes: Path = typer.Option(Path(OUTCOMES), "--outcomes"),
                      events: Path = typer.Option(Path("events"), "--events"),
                      dry_run: bool = typer.Option(False, "--dry-run")) -> None:
        """Convierte seen.json + outcomes.csv en eventos (idempotente)."""
        evs = tracking.import_legacy(State(state), outcomes)
        if dry_run:
            typer.echo(f"{len(evs)} eventos (dry-run)")
            return
        n = EventLog(events).append(evs)
        typer.echo(f"{n} eventos nuevos de {len(evs)}")

    @app.command("archive")
    def archive(stage: str = typer.Option("announced", "--stage"),
                older_than_days: float = typer.Option(3, "--older-than-days"),
                reason: str = typer.Option("archived_stale_pre_v2", "--reason"),
                state: str = typer.Option(STATE, "--state"),
                events: Path = typer.Option(None, "--events", help="Registrar brief_archived aquí"),
                include_legacy: bool = typer.Option(False, "--include-legacy",
                                                    help="Incluir entradas v1 notificadas sin etapa"),
                dry_run: bool = typer.Option(False, "--dry-run")) -> None:
        """Archiva (de forma reversible) las fichas en STAGE más viejas que N días."""
        if dry_run:
            ids = tracking.archive_candidates(State(state), stage, older_than_days, include_legacy=include_legacy)
            typer.echo(f"{len(ids)} fichas se archivarían (dry-run) con motivo {reason}")
            return
        with State.open(state) as st:
            ids = tracking.archive(st, stage, older_than_days, reason, now=datetime.now(timezone.utc),
                                   include_legacy=include_legacy)
            evs = tracking.archive_events(st, ids)
        if events and evs:
            EventLog(events).append(evs)
        typer.echo(f"{len(ids)} fichas archivadas con motivo {reason}; `radar unarchive --reason {reason}` lo revierte")

    @app.command("unarchive")
    def unarchive(reason: str = typer.Option(..., "--reason"),
                  state: str = typer.Option(STATE, "--state"),
                  dry_run: bool = typer.Option(False, "--dry-run")) -> None:
        """Revierte un archivado: restaura la etapa previa de cada ficha."""
        if dry_run:
            st = State(state)
            n = sum(1 for i in st.seen.values() if i.get("stage") == "archived" and i.get("archived_reason") == reason)
            typer.echo(f"{n} fichas se restaurarían (dry-run)")
            return
        with State.open(state) as st:
            ids = tracking.unarchive(st, reason)
        typer.echo(f"{len(ids)} fichas restauradas")


def _empty_state() -> State:
    st = State.__new__(State)
    st.path = Path("/dev/null")
    st.seen, st.hooks = {}, {}
    return st
