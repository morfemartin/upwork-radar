from pathlib import Path

from radar import connects
from radar.events import EventLog
from radar.privacy import PrivacyError

import pytest

FIX = Path(__file__).parent / "fixtures" / "proposals"


def _props():
    ps = connects.load_dir(FIX, "rafnel")
    return connects.attach_lanes(ps, {"9001": {"lane": "web"}, "9002": {"lane": "web"}, "9003": {"lane": "motion_ui"}})


def test_parse_is_defensive_and_accepted_means_submitted():
    ps = {p.proposal_id: p for p in _props()}
    assert set(ps) == {"p1", "p2", "p3", "p4", "p5"}
    assert ps["p1"].status == "submitted" and ps["p1"].raw_status == "Accepted"
    assert ps["p2"].status == "interview" and ps["p2"].connects == 24 and ps["p2"].boosted
    assert ps["p2"].job_id == "9002" and ps["p2"].created.day == 22
    assert ps["p3"].status == "won" and ps["p3"].viewed
    assert ps["p4"].status == "lost" and ps["p5"].status == "withdrawn" and ps["p5"].connects == 0


def test_summaries_and_cost_per_outcome():
    s = connects.summarize(_props(), by="profile")["rafnel"]
    assert s["proposals"] == 5 and s["connects"] == 68 and s["boosted"] == 1
    assert s["viewed"] == 3 and s["interview"] == 2 and s["won"] == 1  # a hire also reached interview
    assert s["connects_per_won"] == 68.0
    lanes = connects.summarize(_props(), by="lane")
    assert lanes["web"]["connects"] == 40 and lanes["?"]["proposals"] == 2
    assert set(connects.summarize(_props(), by="month")) == {"2026-11", "2026-12", "?"}


def test_guard_alerts_boost_budget_and_dead_lane():
    alerts = connects.guard(_props(), monthly_budget=45)
    assert any("boost" in a for a in alerts)
    assert any("2026-11: 40 Connects" in a for a in alerts)
    many = [connects.Proposal(proposal_id=str(i), profile="x", status="submitted", connects=16, lane="painting")
            for i in range(10)]
    assert any("painting" in a and "ninguna vista" in a for a in connects.guard(many))


def test_events_are_private_and_rejected_by_shared_store(tmp_path):
    evs = connects.to_events(_props())
    assert evs and all(e.privacy == "P" for e in evs)
    types = {e.type for e in evs if e.job_id == "9003"}
    assert {"proposal_submitted", "proposal_viewed", "won", "connects_spent"} <= types
    with pytest.raises(PrivacyError):
        EventLog(tmp_path / "shared", privacy_scope="S").append(evs)
    private = EventLog(tmp_path / "private", privacy_scope="P")
    assert private.append(evs) == len(evs) and private.append(connects.to_events(_props())) == 0


def test_shared_totals_have_no_ids():
    t = connects.shared_totals(_props())
    assert t == {"rafnel": {"proposals": 5, "connects": 68, "viewed": 3, "interview": 2, "won": 1}}
