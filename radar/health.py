"""Heartbeat and external dead-man's switch.

Every pipeline stage writes ``health/heartbeat.json`` (atomically) and commits it with
the run. A scheduled GitHub Actions workflow in the ops repository, running on GitHub's
machines, checks that file every hour: if Martín's Mac is off, asleep or the automation
broke, the heartbeat goes stale and the workflow alerts through the ``RADAR_OPS_WEBHOOK``
secret. The webhook URL is read from the environment only and never printed.
"""

from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path

from .store import atomic_write_json


def engine_version() -> str:
    try:
        return metadata.version("upwork-radar")
    except metadata.PackageNotFoundError:
        return "dev"


def beat(path: str | Path, stage: str, run: str | None = None, counts: dict | None = None,
         now: datetime | None = None) -> dict:
    path = Path(path)
    prev = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    now = now or datetime.now(timezone.utc)
    stages = dict(prev.get("stages") or {})
    stages[stage] = now.isoformat()
    data = {"ts": now.isoformat(), "stage": stage, "run": run, "engine": engine_version(),
            "counts": counts or {}, "stages": stages}
    atomic_write_json(path, data)
    return data


def check(path: str | Path, max_age_hours: float, now: datetime | None = None) -> tuple[bool, str]:
    """(healthy, human message in Spanish)."""
    path = Path(path)
    if not path.exists():
        return False, f"Radar: no hay heartbeat ({path.name}). El sistema nunca reportó o el archivo se perdió."
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        ts = datetime.fromisoformat(data["ts"])
    except (ValueError, KeyError):
        return False, "Radar: heartbeat ilegible."
    now = now or datetime.now(timezone.utc)
    age = (now - ts).total_seconds() / 3600
    if age > max_age_hours:
        return False, (f"Radar detenido: último heartbeat hace {age:.1f} h (etapa {data.get('stage')}, "
                       f"run {data.get('run')}). Máximo esperado {max_age_hours:g} h. "
                       "Revisar el Mac de Martín / la automatización.")
    return True, f"Radar OK: heartbeat hace {age:.1f} h (etapa {data.get('stage')})."


def alert(message: str, env: str = "RADAR_OPS_WEBHOOK") -> bool:
    """Post one alert if the webhook secret is present. Returns whether it was sent."""
    url = os.environ.get(env)
    if not url:
        return False
    req = urllib.request.Request(url, data=json.dumps({"text": message}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except Exception:
        return False                   # never surface the URL through the exception text


def workflow_yaml(engine_ref: str = "v2.0.0", max_age_hours: float = 6) -> str:
    """GitHub Actions dead-man's switch for the ops repository (copy to .github/workflows/)."""
    return f"""# Radar dead-man's switch: runs on GitHub, so it works with the Mac off.
name: radar-health
on:
  schedule:
    - cron: "17 * * * *"          # hourly
  workflow_dispatch:
    inputs:
      engine_ref:
        description: "upwork-radar tag to install"
        default: "{engine_ref}"
permissions:
  contents: read
jobs:
  heartbeat:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
      - name: Install engine (pinned)
        run: |
          uv venv --python 3.12
          uv pip install "upwork-radar @ git+https://github.com/morfemartin/upwork-radar@${{{{ inputs.engine_ref || '{engine_ref}' }}}}"
      - name: Check heartbeat
        env:
          RADAR_OPS_WEBHOOK: ${{{{ secrets.RADAR_OPS_WEBHOOK }}}}
        run: .venv/bin/radar health check --file health/heartbeat.json --max-age-hours {max_age_hours:g}
"""
