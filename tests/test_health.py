from datetime import datetime, timedelta, timezone

import yaml
from typer.testing import CliRunner

from radar.cli import app
from radar.health import beat, check, workflow_yaml

runner = CliRunner()
T = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)


def test_beat_and_check(tmp_path):
    p = tmp_path / "health" / "heartbeat.json"
    beat(p, "notify", run="20261211T120000Z", counts={"briefs": 3}, now=T)
    beat(p, "writer", now=T + timedelta(minutes=40))
    ok, msg = check(p, 6, now=T + timedelta(hours=2))
    assert ok and "writer" in msg
    ok, msg = check(p, 6, now=T + timedelta(hours=9))
    assert not ok and "detenido" in msg
    ok, _ = check(tmp_path / "missing.json", 6)
    assert not ok


def test_check_command_alerts_without_echoing_url(tmp_path, monkeypatch):
    import radar.health as h
    sent = []
    monkeypatch.setattr(h, "alert", lambda msg, env="RADAR_OPS_WEBHOOK": sent.append(msg) or True)
    monkeypatch.setenv("RADAR_OPS_WEBHOOK", "https://hooks.slack.com/services/T/B/SECRET")
    r = runner.invoke(app, ["health", "check", "--file", str(tmp_path / "none.json")])
    assert r.exit_code == 1 and sent and "SECRET" not in r.stdout
    beat(tmp_path / "hb.json", "notify")
    r = runner.invoke(app, ["health", "check", "--file", str(tmp_path / "hb.json")])
    assert r.exit_code == 0


def test_alert_without_secret_is_noop(monkeypatch):
    from radar.health import alert
    monkeypatch.delenv("RADAR_OPS_WEBHOOK", raising=False)
    assert alert("x") is False


def test_workflow_template_is_valid_yaml():
    wf = yaml.safe_load(workflow_yaml("v2.0.0", 6))
    assert (wf.get("on") or wf[True])["schedule"][0]["cron"] == "17 * * * *"
    steps = wf["jobs"]["heartbeat"]["steps"]
    assert "secrets.RADAR_OPS_WEBHOOK" in steps[-1]["env"]["RADAR_OPS_WEBHOOK"]
    assert "@${{ inputs.engine_ref || 'v2.0.0' }}" in steps[2]["run"]
    r = runner.invoke(app, ["health", "workflow"])
    assert r.exit_code == 0 and "radar-health" in r.stdout
