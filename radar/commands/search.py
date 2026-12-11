"""`radar sources`, `radar search propose`, `radar search yield`."""

from __future__ import annotations

import json
import os
from pathlib import Path

import typer

ConfigOpt = typer.Option(os.environ.get("RADAR_CONFIG", "config"), "--config", "-c", help="Config directory")


def register(app: typer.Typer) -> None:
    search = typer.Typer(help="Smart Search (proposed searches) and Dynamic Frequency (cadence advice).")

    @app.command("sources")
    def sources_cmd(run: Path) -> None:
        """Write RUN/sources.json: which searches returned each job (provenance)."""
        from ..ingest import duplicates, ingest_sources
        src = ingest_sources(run / "raw")
        (run / "sources.json").write_text(
            json.dumps({k: [s.model_dump(mode="json") for s in v] for k, v in src.items()}, indent=2),
            encoding="utf-8")
        dups = duplicates(src)
        typer.echo(f"{len(src)} jobs con procedencia; {len(dups)} encontrados por más de una búsqueda")

    @search.command("propose")
    def propose(contexts: Path = typer.Option(..., help="Directory with <person>.yaml profile contexts"),
                config: str = ConfigOpt,
                out: Path = typer.Option(None, help="Write the proposal here (default: stdout)")) -> None:
        """Generate PROPOSED searches from each profile's positioning. Nothing is activated."""
        from ..config import load_config
        from ..searchplan import load_agency, load_contexts, propose_searches, to_yaml
        cfg = load_config(config)
        plan = propose_searches(load_contexts(contexts), cfg, agency=load_agency(contexts))
        text = to_yaml(plan)
        if out:
            out.write_text(text, encoding="utf-8")
            typer.echo(f"{len(plan)} búsquedas propuestas en {out} (status: proposed; requieren aprobación)")
        else:
            typer.echo(text)

    @search.command("yield")
    def yield_cmd(inbox: Path = typer.Argument(Path("inbox")), as_json: bool = typer.Option(False, "--json")) -> None:
        """Observed yield per search and a cadence recommendation per time-of-day bucket."""
        from ..searchplan import recommend_cadence, run_yield
        y = run_yield(inbox)
        rec = recommend_cadence(y)
        if as_json:
            typer.echo(json.dumps({"yield": y, "cadence": rec}, indent=2, default=str))
            return
        g = y["global"]
        typer.echo(f"runs {g['runs']} · jobs nuevos/h {g['new_per_hour']:.2f} · pasan/h {g['passing_per_hour']:.3f} · "
                   f"edad mediana de los que pasan {g['median_passing_age_h']} h")
        for b in rec["buckets"]:
            typer.echo(f"  {b['bucket']:>11} UTC: nuevos/run {b['new_per_run']:.1f} · pasan/run {b['passing_per_run']:.2f}"
                       f" → cada {b['every_hours']} h")
        for sid, s in sorted(y["searches"].items()):
            typer.echo(f"  búsqueda {sid}: {s['jobs']} jobs, {s['unique']} únicos, {s['passing']} pasan")
        typer.echo(rec["note"])

    app.add_typer(search, name="search")
