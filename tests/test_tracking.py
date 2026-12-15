import copy
import json
from datetime import datetime, timezone

from typer.testing import CliRunner

from radar import tracking
from radar.cli import app
from radar.contracts import Event
from radar.events import EventLog
from radar.state import State

runner = CliRunner()
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
T0 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)

SEEN = {
    "a": {"first_seen": "2026-11-17T14:03:55+00:00", "notified": True, "stage": "announced", "lane": "branding",
          "identity": "martin_freelancer", "assignee": "rafnel", "score": 67.5},
    "b": {"first_seen": "2026-12-10T14:00:00+00:00", "notified": True, "stage": "announced", "lane": "web"},
    "c": {"first_seen": "2026-11-18T10:00:00+00:00", "notified": True, "stage": "published", "lane": "motion_ui"},
    "d": {"first_seen": "2026-11-18T10:00:00+00:00", "notified": False, "score": 40, "knockouts": ["x"]},
    "e": {"first_seen": "2026-11-19T10:00:00+00:00", "stage": "queued", "queued_runs": 2},
    "f": {"first_seen": "2026-11-19T10:00:00+00:00", "notified": True},          # v1, no stage
}


def _state(tmp_path, seen=SEEN):
    p = tmp_path / "seen.json"
    p.write_text(json.dumps({"seen": copy.deepcopy(seen), "hooks": {}}))
    return p


def test_status_derived_from_state(tmp_path):
    opps = tracking.derive(State(_state(tmp_path)))
    assert {k: o.status for k, o in opps.items()} == {
        "a": "announced", "b": "announced", "c": "published", "d": "new", "e": "queued", "f": "announced"}


def test_events_advance_status_in_time_order_and_flag_anomalies(tmp_path):
    st = State(_state(tmp_path))
    evs = [
        Event(ts=T0.replace(day=25), producer="holder", type="won", job_id="c"),
        Event(ts=T0, producer="holder", type="proposal_submitted", job_id="c"),
        Event(ts=T0.replace(day=22), producer="holder", type="proposal_viewed", job_id="c"),
        Event(ts=T0.replace(day=26), producer="slack", type="decision_go", job_id="c"),   # after won: invalid
        Event(ts=T0, producer="slack", type="decision_go", job_id="zz", payload={"lane": "web"}),
    ]
    opps = tracking.derive(st, evs)
    c = opps["c"]
    assert c.status == "won" and [h[1] for h in c.history][-3:] == ["submitted", "viewed", "won"]
    assert c.anomalies and "won -> go" in c.anomalies[0]
    assert opps["zz"].status == "go" and opps["zz"].lane == "web"


def test_transition_table():
    assert tracking.can_move("published", "submitted")
    assert not tracking.can_move("won", "new")
    assert tracking.can_move("no_reply", "interview")       # a late reply reopens it
    assert tracking.can_move("archived", "announced")       # unarchive


def test_import_legacy_is_idempotent(tmp_path):
    out = tmp_path / "outcomes.csv"
    out.write_text("timestamp,job_id,outcome,identity,lane,score,probability,note\n"
                   "2026-11-21T10:00:00+00:00,c,sent,martin_freelancer,motion_ui,70,0.1,\n"
                   "2026-11-23T10:00:00+00:00,c,interview,martin_freelancer,motion_ui,70,0.1,\n")
    st = State(_state(tmp_path))
    evs = tracking.import_legacy(st, out)
    log = EventLog(tmp_path / "events")
    assert log.append(evs) == len(evs) > 0
    assert log.append(tracking.import_legacy(st, out)) == 0
    opps = tracking.derive(st, log.read())
    assert opps["c"].status == "interview"


def test_archive_is_reversible_exactly(tmp_path):
    p = _state(tmp_path)
    before = json.loads(p.read_text())["seen"]
    with State.open(p) as st:
        ids = tracking.archive(st, "announced", older_than_days=3, reason="archived_stale_pre_v2", now=NOW)
    assert ids == ["a"]                                    # "b" is 1 day old, "f" has no stage
    st = State(p)
    assert st.seen["a"]["stage"] == "archived" and st.seen["a"]["archived_from"] == "announced"
    assert tracking.derive(st)["a"].status == "archived"
    with State.open(p) as st:
        assert tracking.unarchive(st, "archived_stale_pre_v2") == ["a"]
    assert json.loads(p.read_text())["seen"] == before


def test_archive_cli_dry_run_and_events(tmp_path):
    # the CLI archives against the real clock: keep "b" one day old whatever today is
    from datetime import timedelta
    seen = {**SEEN, "b": {**SEEN["b"], "first_seen": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()}}
    p = _state(tmp_path, seen)
    r = runner.invoke(app, ["archive", "--state", str(p), "--older-than-days", "3", "--dry-run"])
    assert r.exit_code == 0 and "1 fichas se archivarían" in r.stdout
    assert json.loads(p.read_text())["seen"]["a"]["stage"] == "announced"
    ev = tmp_path / "events"
    r = runner.invoke(app, ["archive", "--state", str(p), "--older-than-days", "3", "--events", str(ev)])
    assert r.exit_code == 0, r.stdout
    assert [e.type for e in EventLog(ev).read()] == ["brief_archived"]
    r = runner.invoke(app, ["unarchive", "--state", str(p), "--reason", "archived_stale_pre_v2"])
    assert r.exit_code == 0 and "1 fichas restauradas" in r.stdout
    r = runner.invoke(app, ["track", "status", "--state", str(p)])
    assert r.exit_code == 0 and "announced: 3" in r.stdout


def test_reverted_archive_events_do_not_resurrect_archived_status(tmp_path):
    p = _state(tmp_path)
    with State.open(p) as st:
        ids = tracking.archive(st, "announced", older_than_days=3, now=NOW)
        evs = tracking.archive_events(st, ids)
    with State.open(p) as st:
        tracking.unarchive(st, "archived_stale_pre_v2")
    assert tracking.derive(State(p), evs)["a"].status == "announced"
