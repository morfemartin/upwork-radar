import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from typer.testing import CliRunner

from radar import dashboard
from radar.cli import app
from radar.contracts import Event
from radar.events import EventLog

runner = CliRunner()
ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def _setup(tmp_path):
    inbox = tmp_path / "inbox"
    run = inbox / "20261115T190000Z"
    shutil.copytree(ROOT / "tests" / "fixtures" / "raw", run / "raw")
    cfg = str(ROOT / "examples" / "config")
    state = tmp_path / "seen.json"
    assert runner.invoke(app, ["ingest", str(run)]).exit_code == 0
    from radar.config import load_config
    from radar.models import Job
    from radar.score import score_all
    jobs = [Job(**j) for j in json.loads((run / "jobs.json").read_text())]
    scored = score_all(jobs, load_config(cfg), now=datetime(2026, 11, 15, 20, 0, tzinfo=timezone.utc))
    (run / "scored.json").write_text(json.dumps([x.model_dump(mode="json") for x in scored]))
    state.write_text(json.dumps({"seen": {
        "1001": {"first_seen": "2026-11-15T19:00:00+00:00", "notified": True, "stage": "announced",
                 "lane": "motion_ui", "assignee": "sam", "brief": "proposals/x.md"},
        "2002": {"first_seen": "2026-11-10T19:00:00+00:00", "notified": True, "stage": "archived",
                 "archived_from": "announced", "archived_reason": "archived_stale_pre_v2", "assignee": "sam"},
        "3003": {"first_seen": "2026-11-11T19:00:00+00:00", "stage": "published", "assignee": "ana", "brief": "y"},
    }, "hooks": {}}))
    ev = EventLog(tmp_path / "events")
    ev.append([Event(ts=NOW, producer="slack", type="decision_sent", job_id="3003"),
               Event(ts=NOW, producer="slack", type="interview", job_id="3003")])
    return inbox, state, tmp_path / "events"


def test_collect_funnel_and_groups(tmp_path):
    inbox, state, events = _setup(tmp_path)
    d = dashboard.collect(state, events, inbox, now=NOW)
    f = d["funnel"]
    assert f["scored"] >= 3 and f["pass"] == 1 and f["brief"] == 2
    assert f["announced"] == 3 and f["published"] == 1
    assert f["submitted"] == 1 and f["interview"] == 1 and f["won"] == 0
    assert d["archived"] == {"archived_stale_pre_v2": 1}
    assert d["backlog"][0]["job"] == "1001" and round(d["backlog"][0]["age_days"]) == 26
    assert any(r["key"] == "motion_ui" and r["pass"] == 1 for r in d["by_lane"])


def test_render_is_self_contained_and_escapes(tmp_path):
    inbox, state, events = _setup(tmp_path)
    d = dashboard.collect(state, events, inbox, now=NOW)
    d["per_profile"]["<script>x</script>"] = {"announced": 1}
    page = dashboard.render(d)
    assert "<script>x" not in page and "&lt;script&gt;" in page
    assert "http://" not in page and "https://" not in page and "<script" not in page
    assert "Embudo" in page


def test_private_events_are_ignored(tmp_path):
    inbox, state, events = _setup(tmp_path)
    EventLog(events, privacy_scope="P").append(
        [Event(ts=NOW, producer="ana-sync", type="won", job_id="3003", profile="ana", privacy="P")])
    assert dashboard.collect(state, events, inbox, now=NOW)["funnel"]["won"] == 0


def test_cli_build_and_connects(tmp_path):
    inbox, state, events = _setup(tmp_path)
    out = tmp_path / "dash" / "index.html"
    r = runner.invoke(app, ["dash", "build", "--out", str(out), "--state", str(state), "--events", str(events),
                            "--inbox", str(inbox), "--learnings", str(tmp_path / "none")])
    assert r.exit_code == 0 and out.exists()
    totals = tmp_path / "totals.json"
    shutil.copytree(ROOT / "examples" / "config_v2", tmp_path / "c" / "config_v2")
    shutil.copytree(ROOT / "examples" / "knowledge", tmp_path / "c" / "knowledge")
    cfg = str(tmp_path / "c" / "config_v2")
    args = ["dash", "connects", str(ROOT / "tests" / "fixtures" / "proposals"), "--profile", "ana",
            "--state", str(state), "--export-totals", str(totals), "-c", cfg]
    r = runner.invoke(app, args)                  # no written authorization from the holder: nothing leaves
    assert r.exit_code == 2 and not totals.exists()
    (tmp_path / "c" / "knowledge" / "profiles" / "ana.yaml").write_text(
        "person: ana\nidentities: []\nprivacy_default: S\nsync_authorized: true\n")
    r = runner.invoke(app, args)
    assert r.exit_code == 0 and "ALERTA" in r.stdout
    assert json.loads(totals.read_text())["ana"]["connects"] == 68
