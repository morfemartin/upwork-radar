"""`radar policy audit`: implemented configuration vs the agreed commercial policy (read-only)."""

from __future__ import annotations

import os
from pathlib import Path

import typer

from .. import policy_audit
from ..config import load_config


def register(app: typer.Typer) -> None:
    pol = typer.Typer(help="Política comercial: auditoría de coherencia (solo lectura).")
    app.add_typer(pol, name="policy")

    @pol.command("audit")
    def audit(config: str = typer.Option(os.environ.get("RADAR_CONFIG", "config"), "--config", "-c"),
              agreed: Path = typer.Option(..., "--agreed", help="knowledge/commercial-policy.yaml"),
              show_ok: bool = typer.Option(False, "--show-ok")) -> None:
        """Lista discrepancias entre la configuración y la política acordada. Sale con 1 si hay alguna."""
        cfg = load_config(config)
        findings = policy_audit.audit(cfg, policy_audit.load_agreed(agreed))
        counts: dict[str, int] = {}
        for f in findings:
            counts[f.status] = counts.get(f.status, 0) + 1
            if f.status != policy_audit.OK or show_ok:
                typer.echo(f"{f.status:<21} {f.where}: {f.detail}" + (f"  [{f.source}]" if f.source else ""))
        typer.echo("Resumen: " + " · ".join(f"{k} {v}" for k, v in sorted(counts.items())))
        if counts.get(policy_audit.DIFF):
            raise typer.Exit(1)
