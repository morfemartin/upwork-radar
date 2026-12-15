"""Proposal archive commands: import as events, outcome stats, similar references for a job."""

from __future__ import annotations

from pathlib import Path

import typer

from .. import references
from ..config import load_config
from ..events import EventLog


def register(app: typer.Typer) -> None:
    props = typer.Typer(help="Archivo de propuestas enviadas: referencias y aprendizaje.")
    app.add_typer(props, name="proposals")

    @props.command("import")
    def import_(directory: Path = typer.Argument(..., help="Directorio del archivo (*.md con front-matter)"),
                events: Path = typer.Option(Path("events"), "--events"),
                dry_run: bool = typer.Option(False, "--dry-run")) -> None:
        """Registra cada propuesta archivada como evento (enviada + resultado). Idempotente."""
        archive = references.load(directory)
        evs = references.to_events(archive)
        if dry_run:
            typer.echo(f"{len(archive)} propuestas · {len(evs)} eventos (dry-run)")
            return
        n = EventLog(events).append(evs)
        typer.echo(f"{len(archive)} propuestas · {n} eventos nuevos de {len(evs)}")

    @props.command("stats")
    def stats(directory: Path = typer.Argument(...)) -> None:
        """Resultados por arista: qué nos ha funcionado."""
        for lane, counts in sorted(references.stats(references.load(directory)).items()):
            total = sum(counts.values())
            good = counts.get("won", 0) + counts.get("interview", 0)
            detail = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
            typer.echo(f"{lane:>12}: {total} enviadas · {good} entrevista/ganada · {detail}")

    @props.command("similar")
    def similar(text: str = typer.Argument(..., help="Título o texto del job"),
                lane: str = typer.Option(None, "--lane"),
                config: str = typer.Option("config", "--config", "-c"),
                directory: Path = typer.Option(None, "--dir"),
                k: int = typer.Option(3, "-k")) -> None:
        """Las propuestas archivadas más parecidas a un job."""
        d = directory or references.archive_dir(load_config(config))
        for r in references.similar(text, lane, references.load(d), k):
            typer.echo(f"{r['similarity']:.2f} {r.get('outcome', 'sent'):>9} {r.get('lane', '?'):>10} "
                       f"{r.get('title', '?')} ({Path(r['path']).name})")
