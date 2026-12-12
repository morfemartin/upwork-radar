"""Intelligence commands: explain one decision, propose profile-config updates (never writes)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import typer
import yaml

from ..capability import LEVEL_ES
from ..config import load_config
from ..contracts import AgencyContext, ProfileContext
from ..models import Job
from ..replay import run_time
from ..score import score_all

ConfigOpt = typer.Option(os.environ.get("RADAR_CONFIG", "config"), "--config", "-c", help="Config directory")


def explain(run: Path, job_id: str, config: str = ConfigOpt) -> None:
    """Re-score one job of RUN (clock frozen at the run time) and print why it was decided that way."""
    cfg = load_config(config)
    jobs = [Job(**j) for j in json.loads((run / "jobs.json").read_text(encoding="utf-8"))]
    s = next((x for x in score_all(jobs, cfg, now=run_time(run)) if x.job.id == job_id), None)
    if s is None:
        typer.echo(f"{job_id} no está en {run}")
        raise typer.Exit(1)
    typer.echo(f"{s.job.id} · {s.job.title}")
    typer.echo(f"score {s.score:.1f} · P {s.probability:.1%} · pasa: {'sí' if s.passes else 'no'} · "
               f"arista {s.primary_lane} · envía {s.identity} · asignado {s.assignee}")
    for f in s.factors:
        typer.echo(f"  {f.name:22} {f.value:5.2f} × {f.weight:<4g} {f.note}")
    for k in s.knockouts:
        typer.echo(f"  KO: {k}")
    for w in s.warnings:
        typer.echo(f"  aviso: {w}")
    if s.policy:
        typer.echo(f"veredicto {s.policy.verdict} (política v{s.policy.policy_version}, {s.policy.lane_mode})")
        for r in s.policy.reasons:
            typer.echo(f"  - {r}")
    if s.capability:
        typer.echo(f"capacidad: {s.capability['level_es']} · {s.capability['value']:.2f} · {s.capability['explanation']}")
    if s.risk is not None:
        typer.echo(f"riesgo de cliente {s.risk:.2f}: {'; '.join(s.risk_reasons) or 'sin alertas'}")
    if s.combo:
        typer.echo(f"equipo: {' + '.join(s.combo['members'])} ({s.combo['id']}, {s.combo['level_es']})")
    for m in s.portfolio_matches:
        typer.echo(f"  portafolio {m['id']} · {m['level_es']} · {m['fit']:.2f}")


def profile_diff(context_dir: Path, config: str = ConfigOpt) -> None:
    """Compare the professional contexts with profiles.yaml / portfolio.yaml and print PROPOSED changes.

    Nothing is written: proposals go to a PR the team approves.
    """
    cfg = load_config(config)
    profiles: dict[str, ProfileContext] = {}
    agency = None
    for f in sorted(context_dir.glob("*.yaml")):
        data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        if "agency" in data:
            data.pop("level_weights", None)
            agency = AgencyContext(**data)
        elif "person" in data:
            profiles[data["person"]] = ProfileContext(**data)
    lanes = set(cfg.lanes.lanes)
    proposals = 0

    def propose(text: str) -> None:
        nonlocal proposals
        proposals += 1
        typer.echo(f"PROPUESTA {proposals}: {text}")

    idents = {i.id: i for i in cfg.profiles.identities}
    for person, ctx in profiles.items():
        for iid in ctx.identities:
            ident = idents.get(iid)
            if not ident:
                propose(f"{person}: la identidad {iid} del contexto no existe en profiles.yaml")
                continue
            for lane, cred in ctx.credibility.items():
                cur = ident.lane_strength.get(lane, ident.default_strength)
                if cred.contracts >= 3 and cur < 0.7:
                    propose(f"{iid}.lane_strength.{lane}: {cur:g} → ≥0.7 ({cred.contracts} contratos validados)")
            for line in ctx.positioning:
                if line.kind != "core":
                    continue
                for lane in line.lanes:
                    cur = ident.lane_strength.get(lane, ident.default_strength)
                    cap = ctx.capability.get(lane)
                    if cur < 0.5 and cap and cap.level in ("validated", "demonstrated"):
                        propose(f"{iid}.lane_strength.{lane}: {cur:g} refleja solo el historial; el perfil lo "
                                f"posiciona como línea core con {LEVEL_ES[cap.level]} "
                                f"({len(cap.evidence)} evidencias). Con capability_scoring el modelo v2 ya no lo limita.")
        for lane in {l for line in ctx.positioning for l in line.lanes} | set(ctx.capability):
            if lane not in lanes:
                typer.echo(f"nota: {person} usa la arista '{lane}', que no está activa en lanes.yaml "
                           f"(¿exploratoria con el flag apagado?)")
    evidence = {e for c in profiles.values() for cap in c.capability.values() for e in cap.evidence}
    if agency:
        evidence |= {e for combo in agency.combos for e in combo.evidence}
    for item in cfg.portfolio.items:
        if not item.uploaded and item.id in evidence:
            propose(f"portfolio.{item.id}.uploaded: false → true (citado como evidencia publicada en el contexto)")
    if agency:
        people = set(cfg.profiles.people)
        for m in agency.members:
            if m not in people:
                propose(f"profiles.people: falta el integrante de la agencia '{m}' (sin modelar)")
    typer.echo(f"{proposals} propuesta(s). No se modificó ningún archivo.")


def register(app: typer.Typer) -> None:
    app.command("explain")(explain)
    app.command("profile-diff")(profile_diff)
