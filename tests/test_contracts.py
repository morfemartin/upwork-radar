import json
import shutil
from datetime import datetime, timezone

import pytest
from typer.testing import CliRunner

from radar.cli import app
from radar.config import FeaturesConfig, PolicyConfig, load_config
from radar.contracts import Event, ProfileContext
from radar.events import EventLog
from radar.privacy import PrivacyError, export_shared, scan
from radar.replay import diff, replay, run_time
from radar.state import State

from .conftest import ROOT

runner = CliRunner()
CFG = str(ROOT / "examples" / "config")
T = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def test_event_ids_are_deterministic_and_appends_idempotent(tmp_path):
    log = EventLog(tmp_path / "events")
    e1 = Event(ts=T, producer="radar", type="job_scored", job_id="1", payload={"score": 70})
    e2 = Event(ts=T, producer="radar", type="job_scored", job_id="1", payload={"score": 70})
    assert e1.event_id == e2.event_id
    assert log.append([e1]) == 1
    assert log.append([e2, e1]) == 0
    assert (tmp_path / "events" / "radar" / "2026-12.jsonl").exists()
    assert len(list(log.read())) == 1


def test_event_key_dedups_retries_with_different_timestamps(tmp_path):
    log = EventLog(tmp_path / "e")
    a = Event(ts=T, producer="slack", type="decision_go", job_id="9", payload={"key": "171.0001"})
    b = Event(ts=T.replace(minute=5), producer="slack", type="decision_go", job_id="9", payload={"key": "171.0001"})
    assert log.append([a, b]) == 1


def test_producers_write_separate_partitions(tmp_path):
    log = EventLog(tmp_path / "e")
    log.append([Event(ts=T, producer="radar", type="heartbeat"), Event(ts=T, producer="writer", type="heartbeat")])
    assert sorted(p.parent.name for p in (tmp_path / "e").glob("*/*.jsonl")) == ["radar", "writer"]


def test_shared_store_refuses_private_and_secret_events(tmp_path):
    log = EventLog(tmp_path / "e", privacy_scope="S")
    with pytest.raises(PrivacyError):
        log.append([Event(ts=T, producer="rafnel-sync", type="proposal_viewed", profile="rafnel", privacy="P")])
    with pytest.raises(PrivacyError):
        log.append([Event(ts=T, producer="radar", type="heartbeat",
                          payload={"x": "https://hooks.slack.com/services/T000/B000/XXXX"})])
    with pytest.raises(PrivacyError):
        log.append([Event(ts=T, producer="radar", type="heartbeat", payload={"note": "write me at a@b.com"})])
    private = EventLog(tmp_path / "p", privacy_scope="P")
    assert private.append([Event(ts=T, producer="rafnel-sync", type="proposal_viewed", profile="rafnel",
                                 privacy="P")]) == 1


def test_export_shared_only_whitelisted_fields():
    rec = {"lanes": ["techpack"], "rate": 15, "bio": "long", "credibility": {"techpack": {"contracts": 0}}}
    assert export_shared(rec, ["lanes", "credibility.techpack"]) == \
        {"lanes": ["techpack"], "credibility": {"techpack": {"contracts": 0}}}
    assert scan({"a": ["xoxb-123-456-abc"]}) == ["secret"]


def test_drafting_and_sending_are_locked_off():
    assert FeaturesConfig().auto_send is False
    with pytest.raises(ValueError):
        FeaturesConfig(auto_send=True)
    with pytest.raises(ValueError):
        FeaturesConfig(auto_draft=True)


def test_optional_v2_config_defaults_keep_v1_behaviour():
    cfg = load_config(CFG)
    assert not any(v for k, v in cfg.features.model_dump().items() if k != "context_dir")
    assert cfg.policy.version == "0"


def test_policy_lane_override_inherits_default():
    p = PolicyConfig(default={"min_fixed": 100, "max_proposals": 50}, lanes={"motion_ui": {"min_fixed": 800}})
    lp = p.for_lane("motion_ui")
    assert lp.min_fixed == 800 and lp.max_proposals == 50
    assert p.for_lane("unknown").min_fixed == 100


def test_profile_context_lane_line():
    ctx = ProfileContext(person="x", positioning=[
        {"kind": "core", "lanes": ["motion_ui", "web"], "weight": 0.8},
        {"kind": "expansion", "lanes": ["ai_systems"], "weight": 0.2, "exploratory": True}])
    assert ctx.lane_line("ai_systems").exploratory
    assert ctx.lane_line("painting") is None


def test_state_v2_atomic_queue_and_outbox(tmp_path):
    path = tmp_path / "s" / "seen.json"
    with State.open(path) as st:
        st.queue("a", run="r1", score=70)
        st.outbox_begin("b", "notify")
        st.outbox_done("b", ok=False)
    st = State(path)
    assert not st.is_seen("a") and st.seen["a"]["queued_runs"] == 1
    assert st.outbox("b") == "uncertain"
    assert json.loads(path.read_text())["version"] == 2
    assert not list(path.parent.glob(".seen.json.*"))      # no temp files left behind


def test_v1_state_file_still_loads(tmp_path):
    p = tmp_path / "seen.json"
    p.write_text(json.dumps({"seen": {"1": {"stage": "announced"}}, "hooks": {}}))
    assert State(p).is_seen("1")


def _pipeline(tmp_path, monkeypatch):
    import radar.filters as filters
    from .conftest import NOW
    monkeypatch.setattr(filters, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW)}))
    run = tmp_path / "inbox" / "r1"
    shutil.copytree(ROOT / "tests" / "fixtures" / "raw", run / "raw")
    state = str(tmp_path / "seen.json")
    for cmd in (["ingest", str(run)], ["score", str(run), "-c", CFG, "--state", state],
                ["brief", str(run), "--out", str(tmp_path / "p"), "-c", CFG]):
        assert runner.invoke(app, cmd).exit_code == 0
    return run, state


def test_notify_failure_is_uncertain_and_never_reposted(tmp_path, monkeypatch):
    import radar.cli as cli
    run, state = _pipeline(tmp_path, monkeypatch)
    calls = []

    def boom(msg):
        calls.append(msg)
        raise OSError("timeout")

    monkeypatch.setattr(cli, "post", boom)
    r = runner.invoke(app, ["notify", str(run), "-c", CFG, "--state", state])
    assert r.exit_code == 0 and "inciertas" in r.stdout
    monkeypatch.setattr(cli, "post", lambda m: calls.append(m))
    runner.invoke(app, ["notify", str(run), "-c", CFG, "--state", state])
    assert len(calls) == 1                       # the uncertain job is not posted again
    assert State(state).outbox("1001") == "uncertain"


def test_run_time_and_replay_are_deterministic(tmp_path, cfg):
    assert run_time("20261205T135524Z") == datetime(2026, 12, 5, 13, 55, 24, tzinfo=timezone.utc)
    assert run_time("20261116T-rewrite") is None
    inbox = tmp_path / "inbox"
    run = inbox / "20261115T190000Z"
    shutil.copytree(ROOT / "tests" / "fixtures" / "raw", run / "raw")
    assert runner.invoke(app, ["ingest", str(run)]).exit_code == 0
    a, b = replay(inbox, cfg), replay(inbox, cfg)
    assert diff(a, b) == []
    assert a["20261115T190000Z"]["1001"]["passes"] is True
    golden = tmp_path / "golden.json"
    r = runner.invoke(app, ["replay", str(inbox), "-c", CFG, "--out", str(golden)])
    assert r.exit_code == 0
    r = runner.invoke(app, ["replay", str(inbox), "-c", CFG, "--golden", str(golden)])
    assert r.exit_code == 0 and "0 diferencias" in r.stdout


def test_exploratory_lanes_load_only_with_flag(tmp_path):
    import yaml
    src = ROOT / "examples" / "config"
    dst = tmp_path / "cfg"
    shutil.copytree(src, dst)
    (dst / "lanes.exploratory.yaml").write_text(yaml.safe_dump({"lanes": {"ai_systems": {
        "label": "AI systems", "priority": 0.5, "terms": {"ai agent": 4, "automation": 2}}}}))
    assert "ai_systems" not in load_config(dst).lanes.lanes
    (dst / "features.yaml").write_text("exploratory_lanes: true\n")
    cfg = load_config(dst)
    assert cfg.lanes.lanes["ai_systems"].exploratory is True


def test_strategy_overlay_switches_lane_policy(tmp_path):
    dst = tmp_path / "cfg"
    shutil.copytree(ROOT / "examples" / "config", dst)
    (dst / "strategy").mkdir()
    (dst / "strategy" / "embroidery.yaml").write_text(
        "active: c\noptions:\n  current: {min_fixed: 15}\n  c: {disabled: true}\n")
    assert load_config(dst).policy.for_lane("embroidery").disabled is True
    (dst / "strategy" / "embroidery.yaml").write_text("active: current\noptions:\n  current: {min_fixed: 15}\n")
    lp = load_config(dst).policy.for_lane("embroidery")
    assert lp.min_fixed == 15 and not lp.disabled


def test_identifiers_are_not_contacts_but_phones_are():
    assert scan({"job": "2007213043033463849", "ts": "1733923456.000200", "key": "171.0001"}) == []
    assert scan({"n": "+58 412 555 1234"}) == ["contact"]
    assert scan({"n": "(305) 555-1234"}) == ["contact"]
    assert scan({"n": "ping me at x.y@mail.com"}) == ["contact"]


def test_atomic_write_keeps_normal_file_mode(tmp_path):
    import os
    from radar.store import atomic_write
    p = tmp_path / "x.json"
    atomic_write(p, "{}")
    umask = os.umask(0)
    os.umask(umask)
    assert (p.stat().st_mode & 0o777) == (0o666 & ~umask)


def test_slack_bot_alert_is_reactable_end_to_end(tmp_path, monkeypatch):
    """With slack_bot on, notify sends each job through the bot (its ts is stored) and a ✅ on that
    message comes back as one decision event; with the flag off the webhook path is unchanged."""
    import radar.cli as cli
    import radar.slackbot as sb
    run, state = _pipeline(tmp_path, monkeypatch)
    cfg_dir = tmp_path / "cfg"
    shutil.copytree(CFG, cfg_dir)
    (cfg_dir / "features.yaml").write_text("slack_bot: true\n")
    fake = sb.FakeTransport({"reactions.get": {"ok": True, "message": {"reactions": [
        {"name": "white_check_mark", "users": ["U_RAF"]}]}}})
    monkeypatch.setattr(sb, "UrllibTransport", lambda *a, **k: fake)
    monkeypatch.setattr(cli, "post", lambda m: (_ for _ in ()).throw(AssertionError("webhook used")))
    monkeypatch.setenv("SLACK_BOT_TOKEN", "test-token")
    monkeypatch.setenv("SLACK_CHANNEL_ID", "C1")
    r = runner.invoke(app, ["notify", str(run), "-c", str(cfg_dir), "--state", state])
    assert r.exit_code == 0, r.stdout
    sent = {j: i["slack_ts"] for j, i in State(state).seen.items() if i.get("slack_ts")}
    assert sent and [m for m, _ in fake.calls] == ["chat.postMessage"] * len(sent)
    r = runner.invoke(app, ["slack", "sync-reactions", "--events", str(tmp_path / "ev"),
                            "--state", state, "-c", str(cfg_dir)])
    assert r.exit_code == 0 and f"{len(sent)} decisiones nuevas" in r.stdout
    r = runner.invoke(app, ["slack", "sync-reactions", "--events", str(tmp_path / "ev"),
                            "--state", state, "-c", str(cfg_dir)])
    assert "0 decisiones nuevas" in r.stdout          # polling twice never duplicates a decision
