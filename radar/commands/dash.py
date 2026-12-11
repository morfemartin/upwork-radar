"""Dashboard and Connects reports (read-only)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import typer

from .. import capability as capmod
from .. import connects as connects_mod
from ..config import load_config
from .. import dashboard
from ..contracts import Event, utcnow
from ..events import EventLog
from ..state import State


def register(app: typer.Typer) -> None:
    dash = typer.Typer(help="Panel de inteligencia comercial (HTML estático) e informes de Connects.")
    app.add_typer(dash, name="dash")

    @dash.command("build")
    def build(out: Path = typer.Option(Path("dashboard/index.html"), "--out"),
              state: str = typer.Option(os.environ.get("RADAR_STATE", "state/seen.json"), "--state"),
              events: Path = typer.Option(None, "--events"),
              inbox: Path = typer.Option(Path("inbox"), "--inbox"),
              learnings: Path = typer.Option(Path("knowledge/learnings"), "--learnings"),
              connects_totals: Path = typer.Option(None, "--connects-totals",
                                                   help="JSON de totales exportados por cada titular")) -> None:
        """Genera el panel con datos compartidos (clase S)."""
        path = dashboard.build(out, state_path=state if Path(state).exists() else None,
                               events_dir=events if events and events.exists() else None,
                               inbox=inbox, learnings_dir=learnings if learnings.exists() else None,
                               connects_totals=connects_totals)
        typer.echo(str(path))

    @dash.command("connects")
    def connects(proposals_dir: Path = typer.Argument(..., help="Respuestas guardadas de list_freelancer_proposals"),
                 profile: str = typer.Option(..., "--profile"),
                 state: str = typer.Option(os.environ.get("RADAR_STATE", "state/seen.json"), "--state"),
                 by: str = typer.Option("lane", "--by", help="profile | lane | month"),
                 monthly_budget: int = typer.Option(None, "--monthly-budget"),
                 export_totals: Path = typer.Option(None, "--export-totals",
                                                    help="Escribe solo los totales agregados (compartibles)"),
                 config: str = typer.Option(os.environ.get("RADAR_CONFIG", "config"), "--config", "-c"),
                 events: Path = typer.Option(None, "--events",
                                             help="Registra sync_completed (solo conteo) en el log compartido")) -> None:
        """Gasto y retorno de Connects de un perfil, con alertas. Solo lectura (lee archivos guardados
        por el titular; nunca llama a Upwork). Compartir totales exige su autorización escrita."""
        if export_totals or events:
            ctx = capmod.load_contexts(load_config(config))
            pc = ctx.profiles.get(profile) if ctx else None
            if pc is None or not pc.sync_authorized or pc.privacy_default != "S":
                typer.echo(f"{profile} no ha autorizado compartir totales (sync_authorized: true y privacidad S "
                           f"en su perfil). No se exporta nada.")
                raise typer.Exit(2)
        seen = State(state).seen if Path(state).exists() else {}
        ps = connects_mod.attach_lanes(connects_mod.load_dir(proposals_dir, profile), seen)
        for k, g in connects_mod.summarize(ps, by=by).items():
            typer.echo(f"{k:>12}: {g['proposals']:3} propuestas · {g['connects']:4} Connects · vistas {g['viewed']} · "
                       f"entrevistas {g['interview']} · ganadas {g['won']} · Connects/entrevista "
                       f"{g['connects_per_interview'] or '—'}")
        for a in connects_mod.guard(ps, monthly_budget=monthly_budget):
            typer.echo(f"ALERTA {a}")
        if export_totals:
            export_totals.write_text(json.dumps(connects_mod.shared_totals(ps), indent=2), encoding="utf-8")
        if events:
            now = utcnow()
            EventLog(events).append([Event(ts=now, producer=f"{profile}-sync", type="sync_completed", profile=profile,
                                           payload={"source": "upwork_proposals", "count": len(ps),
                                                    "key": f"{profile}:{now.date().isoformat()}"})])
            typer.echo(f"sync_completed registrado para {profile} ({len(ps)} propuestas)")
