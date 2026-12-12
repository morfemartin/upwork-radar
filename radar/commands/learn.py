"""Commercial learning commands: ladder status and gate checks. Never promotes to rule."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import typer

from .. import learning

DIR = Path("knowledge/learnings")


def register(app: typer.Typer) -> None:
    learn = typer.Typer(help="Aprendizaje comercial: hechos, observaciones, hipótesis y patrones validados.")
    app.add_typer(learn, name="learn")

    @learn.command("status")
    def status(directory: Path = typer.Option(DIR, "--dir")) -> None:
        """Cuántos aprendizajes hay en cada escalón y cuáles están listos para validar."""
        items = learning.load_dir(directory)
        for lvl, n in learning.ladder_counts(items).items():
            typer.echo(f"{lvl:>11}: {n}")
        ready = [i.id for i in items if learning.can_validate(i)]
        if ready:
            typer.echo("listas para validar (falta solo el PR de la regla): " + ", ".join(ready))

    @learn.command("check")
    def check(learning_id: str, directory: Path = typer.Option(DIR, "--dir"),
              as_of: str = typer.Option(None, "--as-of", help="YYYY-MM-DD; por defecto hoy")) -> None:
        """Qué compuertas pasa o falla una hipótesis. Exit 1 si alguna falla."""
        lrn = learning.load(directory / f"{learning_id}.yaml")
        results = learning.check(lrn, date.fromisoformat(as_of) if as_of else None)
        typer.echo(f"{lrn.id} [{lrn.level}] {lrn.title}")
        for g in results:
            typer.echo(f"  {'OK ' if g.ok else 'NO '} {g.gate:9} {g.detail}")
        raise typer.Exit(0 if all(g.ok for g in results) else 1)
