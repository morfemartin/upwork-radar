import json
import shutil
from datetime import datetime, timezone

import pytest
from typer.testing import CliRunner

from radar.cli import app
from radar.events import EventLog
from radar.slackbot import (FakeTransport, SlackClient, SlackError, UrllibTransport, poll_reactions, redact,
                            webhook_post)
from radar.state import State

from .conftest import ROOT

runner = CliRunner()
FIX = ROOT / "tests" / "fixtures" / "slack"
T = datetime(2026, 12, 11, tzinfo=timezone.utc)


def test_post_then_update_same_message(tmp_path):
    t = FakeTransport()
    c = SlackClient(t, "C1")
    path = tmp_path / "seen.json"
    with State.open(path) as st:
        ts1 = c.post_or_update("1001", "anunciado", None, st)
    with State.open(path) as st:
        ts2 = c.post_or_update("1001", "propuesta lista", [{"type": "section"}], st)
    assert ts1 == ts2
    assert [m for m, _ in t.calls] == ["chat.postMessage", "chat.update"]
    assert t.calls[1][1]["ts"] == ts1
    assert State(path).seen["1001"]["slack_channel"] == "C1"


def test_reactions_become_idempotent_decision_events(tmp_path):
    c = SlackClient(FakeTransport.from_dir(FIX), "C1")
    evs = poll_reactions(c, {"1001": ("C1", "1700000000.000001")}, {"U_RAF": "rafnel"}, now=lambda: T)
    kinds = sorted((e.type, e.profile or "") for e in evs)
    assert kinds == [("decision_go", "rafnel"), ("decision_watch", ""), ("decision_watch", "rafnel")]
    log = EventLog(tmp_path / "events")
    assert log.append(evs) == 3
    again = poll_reactions(SlackClient(FakeTransport.from_dir(FIX), "C1"), {"1001": ("C1", "1700000000.000001")},
                           {"U_RAF": "rafnel"}, now=lambda: datetime(2026, 12, 12, tzinfo=timezone.utc))
    assert log.append(again) == 0                  # polled later, same reactions: nothing new


def test_slack_error_is_redacted():
    c = SlackClient(FakeTransport({"chat.postMessage": {"ok": False,
                                                         "error": "bad xoxb-1234-abcd https://hooks.slack.com/services/T/B/X"}}),
                    "C1")
    with pytest.raises(SlackError) as e:
        c._call("chat.postMessage", {})
    assert "xoxb" not in str(e.value) and "hooks.slack.com" not in str(e.value)
    assert redact("token xoxp-9-9 ok") == "token [redacted] ok"


def test_transport_never_shows_token(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-secret-value")
    t = UrllibTransport()
    assert bool(t) and "xoxb" not in repr(t)
    monkeypatch.delenv("SLACK_BOT_TOKEN")
    with pytest.raises(SlackError):
        UrllibTransport()("chat.postMessage", {})


def test_webhook_fallback_redacts():
    def boom(p):
        raise OSError("failed https://hooks.slack.com/services/T0/B0/zzz")
    with pytest.raises(SlackError) as e:
        webhook_post({"text": "x"}, boom)
    assert "hooks.slack.com" not in str(e.value)
    sent = []
    webhook_post({"text": "x"}, sent.append)
    assert sent == [{"text": "x"}]


def test_sync_reactions_command_respects_flag(tmp_path):
    cfg = tmp_path / "config"
    shutil.copytree(ROOT / "examples" / "config", cfg)
    state = tmp_path / "seen.json"
    state.write_text(json.dumps({"seen": {"1001": {"slack_ts": "1700000000.000001", "slack_channel": "C1"}}}))
    args = ["slack", "sync-reactions", "--events", str(tmp_path / "ev"), "--state", str(state), "-c", str(cfg),
            "--fixtures", str(FIX)]
    r = runner.invoke(app, args)
    assert r.exit_code == 2 and "apagado" in r.stdout
    r = runner.invoke(app, args + ["--dry-run"])
    assert r.exit_code == 0 and "3 decisiones (dry-run" in r.stdout
    assert not (tmp_path / "ev").exists()
    (cfg / "features.yaml").write_text("slack_bot: true\n")
    r = runner.invoke(app, args)
    assert r.exit_code == 0 and "3 decisiones nuevas" in r.stdout
    r = runner.invoke(app, args)
    assert "0 decisiones nuevas" in r.stdout
