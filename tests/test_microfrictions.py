"""Pre-merge corrections: role check, real quotas, cross-run reposts, policy audit, legacy archive,
dashboard data availability."""

import json
import shutil
from datetime import datetime, timedelta, timezone

import yaml
from typer.testing import CliRunner

from radar import dashboard, quota, reposts, tracking
from radar.cli import app
from radar.clients import risk_index
from radar.config import load_config
from radar.contracts import Event, PolicyDecision
from radar.events import EventLog
from radar.filters import knockouts, off_target_role
from radar.models import Client, Job, LaneHit, ScoredJob
from radar.policy_audit import DIFF, NOPOLICY, OK, PENDING, audit
from radar.state import State

from .conftest import ROOT

runner = CliRunner()
DAY = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)


def _cfg(tmp_path, base="config_v2"):
    dst = tmp_path / "cfg" / base
    shutil.copytree(ROOT / "examples" / base, dst)
    if base == "config_v2":
        shutil.copytree(ROOT / "examples" / "knowledge", tmp_path / "cfg" / "knowledge")
    return dst


def _add_roles(dst):
    lanes = yaml.safe_load((dst / "lanes.yaml").read_text())
    lanes["roles"] = {"off_target": ["copywriter", "market research", "project manager", "ugc creator"],
                      "ours": ["designer", "developer", "animator"]}
    (dst / "lanes.yaml").write_text(yaml.safe_dump(lanes))


# --------------------------------------------------------------------------- 1. role check

def test_off_target_role_in_title_is_knocked_out(tmp_path):
    dst = _cfg(tmp_path, "config")
    _add_roles(dst)
    cfg = load_config(dst)
    copy = Job(id="c1", title="Product Copywriter for Wellness Brand Landing Pages")
    assert off_target_role(copy, cfg) == "copywriter"
    assert off_target_role(Job(id="c2", title="Copywriter & Web Designer"), cfg) is None
    assert off_target_role(Job(id="c3", title="Project Manager for Shopify Builds"), cfg) == "project manager"
    assert off_target_role(Job(id="c4", title="Shopify Developer for landing pages"), cfg) is None
    ko, _ = knockouts(copy, [LaneHit(lane="web", strength=0.8, terms=["landing pages"])], cfg)
    assert "rol fuera de nuestras capacidades (copywriter)" in ko


def test_without_roles_config_nothing_changes(cfg):
    assert off_target_role(Job(id="c1", title="Product Copywriter"), cfg) is None


# --------------------------------------------------------------------------- 2/5. quotas

def _sj(jid, lane, score=80.0, mode="core", verdict="pass"):
    return ScoredJob(job=Job(id=jid, title=f"job {jid}"), lanes=[LaneHit(lane=lane, strength=1, terms=[])],
                     score=score, passes=verdict == "pass",
                     policy=PolicyDecision(verdict=verdict, lane_mode=mode, policy_version="t"))


def test_exploratory_daily_cap_holds_across_runs_and_resets_next_day(tmp_path):
    cfg = load_config(_cfg(tmp_path))
    assert quota.exploratory_limits(cfg) == {"ai_systems": 2}
    st = State(tmp_path / "seen.json")
    # run 1: three exploratory reviews, only two may go out
    run1 = [_sj(f"a{i}", "ai_systems", score=90 - i, mode="exploratory", verdict="review") for i in range(3)]
    quota.apply(run1, st, cfg, DAY)
    sent = [s for s in run1 if s.policy.verdict == "review"]
    assert [s.job.id for s in sent] == ["a0", "a1"]
    assert run1[2].policy.verdict == "reject" and "tope diario" in run1[2].knockouts[0]
    for s in sent:
        quota.record(st, s, cfg, "review", DAY)
        st.mark(s.job.id, notified=True, stage="review_alerted", lane=s.primary_lane)
    # run 2, same day: the ledger already holds two, nothing else goes out
    run2 = [_sj("a9", "ai_systems", score=99, mode="exploratory", verdict="review")]
    quota.apply(run2, st, cfg, DAY + timedelta(hours=3))
    assert run2[0].policy.verdict == "reject"
    # core work is never limited by the exploratory cap
    core = [_sj("w1", "web")]
    quota.apply(core, st, cfg, DAY)
    assert core[0].passes
    # next day the cap resets
    run3 = [_sj("a10", "ai_systems", mode="exploratory", verdict="review")]
    quota.apply(run3, st, cfg, DAY + timedelta(days=1))
    assert run3[0].policy.verdict == "review"


def test_ledger_survives_save_and_reload(tmp_path):
    cfg = load_config(_cfg(tmp_path))
    p = tmp_path / "seen.json"
    st = State(p)
    quota.record(st, _sj("a1", "ai_systems", mode="exploratory", verdict="review"), cfg, "review", DAY)
    st.save()
    assert quota.used(State(p), "ai_systems", day="2026-12-11", mode="exploratory") == 1


def test_embroidery_monthly_cap_from_strategy_option(tmp_path):
    dst = _cfg(tmp_path, "config")
    (dst / "strategy").mkdir()
    (dst / "strategy" / "embroidery.yaml").write_text(
        "active: b\noptions:\n  current: {min_fixed: 10, review_fixed: 50, monthly_cap: null}\n"
        "  b: {min_fixed: 10, review_fixed: 50, monthly_cap: 2}\n")
    cfg = load_config(dst)
    st = State(tmp_path / "seen.json")
    for i, d in enumerate([DAY.replace(day=1), DAY.replace(day=5)]):
        quota.record(st, ScoredJob(job=Job(id=f"e{i}", title="x"), passes=True,
                                   lanes=[LaneHit(lane="embroidery", strength=1, terms=[])]), cfg, "brief", d)
    batch = [ScoredJob(job=Job(id="e9", title="x"), passes=True, score=90,
                       lanes=[LaneHit(lane="embroidery", strength=1, terms=[])])]
    quota.apply(batch, st, cfg, DAY)
    assert not batch[0].passes and "tope mensual de embroidery" in batch[0].knockouts[0]
    batch[0].passes, batch[0].knockouts = True, []
    quota.apply(batch, st, cfg, DAY.replace(month=12, day=1) + timedelta(days=31))   # January: new month
    assert batch[0].passes
    # option `current` has no cap: same ledger, nothing is blocked
    (dst / "strategy" / "embroidery.yaml").write_text(
        "active: current\noptions:\n  current: {min_fixed: 10, review_fixed: 50, monthly_cap: null}\n")
    batch[0].knockouts = []
    quota.apply(batch, st, load_config(dst), DAY)
    assert batch[0].passes


# --------------------------------------------------------------------------- 3. reposts

def _client():
    return Client(country="United States", total_spent=12000, rating=4.9, total_reviews=14, jobs_posted=30)


def test_repost_detected_across_runs_with_new_id_and_jobs_posted():
    reg: dict = {}
    first = Job(id="111", title="Animated explainer video for our SaaS dashboard", client=_client())
    reposts.register(reg, first, "20261201T100000Z", DAY - timedelta(days=10))
    c2 = _client()
    c2.jobs_posted = 31                                  # changes with every posting
    again = Job(id="222", title="SaaS dashboard animated explainer video", client=c2)
    assert reposts.detect(again, reg) == ["111"]
    other = Job(id="333", title="Shopify theme bug fixes", client=_client())
    assert reposts.detect(other, reg) == []
    newbie = Job(id="444", title="Animated explainer video for our SaaS dashboard", client=Client(country="US"))
    assert reposts.detect(newbie, reg) == []             # no history: brand-new accounts look alike
    risk, reasons = risk_index(again, reposted_from=["111"])
    base, _ = risk_index(again)
    assert risk > base and any("republicación" in r for r in reasons)
    reposts.prune(reg, DAY + timedelta(days=200))
    assert reg == {}


def test_repost_is_flagged_by_the_cli_in_a_later_run(tmp_path, monkeypatch):
    import radar.cli as cli
    cfg = str(_cfg(tmp_path))
    state = str(tmp_path / "seen.json")
    monkeypatch.setattr(cli, "post", lambda m: None)
    jobs = {"20261210T100000Z": Job(id="9001", title="Product launch video for our SaaS app",
                                    budget_fixed=1500, client=_client()),
            "20261211T100000Z": Job(id="9002", title="SaaS app product launch video",
                                    budget_fixed=1500, client=_client())}
    for name, job in jobs.items():
        run = tmp_path / "inbox" / name
        run.mkdir(parents=True)
        (run / "jobs.json").write_text(json.dumps([job.model_dump(mode="json")]))
        assert runner.invoke(app, ["score", str(run), "-c", cfg, "--state", state]).exit_code == 0
        assert runner.invoke(app, ["notify", str(run), "-c", cfg, "--state", state]).exit_code == 0
    scored = json.loads((tmp_path / "inbox" / "20261211T100000Z" / "scored.json").read_text())
    assert scored[0]["reposted_from"] == ["9001"]
    assert any("republicación" in r for r in scored[0]["risk_reasons"])


# --------------------------------------------------------------------------- 4. policy audit

def _agreed():
    return {"lanes": {"motion_ui": {"min_fixed": 400, "review_fixed": 1000, "sources": ["x"]},
                      "techpack": {"min_fixed": 300}, "web": {}}}


def test_policy_audit_reports_discrepancies_and_unwritten_values(tmp_path):
    cfg = load_config(_cfg(tmp_path))
    found = {(f.status, f.where) for f in audit(cfg, _agreed())}
    assert (OK, "policy.yaml · motion_ui.min_fixed") in found
    assert (DIFF, "policy.yaml · techpack.min_fixed") in found          # example config says 150
    assert (NOPOLICY, "policy.yaml · web") in found


def test_policy_audit_cli_exit_code_and_pending_strategy(tmp_path):
    dst = _cfg(tmp_path)
    (dst / "strategy").mkdir()
    (dst / "strategy" / "motion_ui.yaml").write_text(
        "active: current\noptions:\n  current: {min_fixed: 400}\n  a: {min_fixed: 800}\n")
    agreed = tmp_path / "agreed.yaml"
    agreed.write_text(yaml.safe_dump({"lanes": {"motion_ui": {"min_fixed": 400}}}))
    r = runner.invoke(app, ["policy", "audit", "-c", str(dst), "--agreed", str(agreed)])
    assert r.exit_code == 0, r.stdout
    assert PENDING in r.stdout and "DISCREPANCIA" not in r.stdout
    (dst / "strategy" / "motion_ui.yaml").write_text("active: current\noptions:\n  current: {min_fixed: 250}\n")
    r = runner.invoke(app, ["policy", "audit", "-c", str(dst), "--agreed", str(agreed)])
    assert r.exit_code == 1 and "DISCREPANCIA" in r.stdout


def test_policy_floor_is_the_single_source_of_budget_knockouts(tmp_path):
    dst = _cfg(tmp_path, "config")
    (dst / "policy.yaml").write_text("lanes:\n  techpack: {min_fixed: 300, review_fixed: 350}\n")
    cfg = load_config(dst)
    hit = [LaneHit(lane="techpack", strength=1, terms=[])]
    ko, _ = knockouts(Job(id="t", title="Tech pack", budget_fixed=250), hit, cfg)
    assert any("mínimo acordado para techpack" in k for k in ko)
    ko, warn = knockouts(Job(id="t", title="Tech pack", budget_fixed=320), hit, cfg)
    assert not any("presupuesto" in k for k in ko) and any("objetivo $350" in w for w in warn)


# --------------------------------------------------------------------------- 6. legacy archive

def test_legacy_briefs_are_archived_and_restored_exactly(tmp_path):
    p = tmp_path / "seen.json"
    legacy = {"assignee": "sam", "brief": "proposals/old.md", "first_seen": "2026-11-16T10:00:00+00:00",
              "identity": "x", "lane": "web", "lint_ok": True, "notified": True, "probability": 0.2, "score": 61}
    p.write_text(json.dumps({"seen": {"L1": dict(legacy), "N1": {"first_seen": "2026-11-16T10:00:00+00:00",
                                                                 "notified": False}}, "hooks": {}}))
    st = State(p)
    assert tracking.archive(st, now=DAY) == []                       # old behaviour: not included
    assert tracking.archive(st, now=DAY, include_legacy=True) == ["L1"]
    assert st.seen["L1"]["stage"] == "archived" and st.seen["L1"]["archived_from"] is None
    assert "stage" not in st.seen["N1"]
    assert tracking.unarchive(st, "archived_stale_pre_v2") == ["L1"]
    assert st.seen["L1"] == legacy


# --------------------------------------------------------------------------- 7. dashboard

def test_dashboard_separates_no_activity_from_no_synced_data(tmp_path):
    state = tmp_path / "seen.json"
    state.write_text(json.dumps({"seen": {"1": {"stage": "published", "assignee": "sam", "brief": "b",
                                                "first_seen": "2026-12-01T00:00:00+00:00"}}, "hooks": {}}))
    ev = tmp_path / "events"
    EventLog(ev).append([Event(ts=DAY, producer="radar", type="job_scored", job_id="1")])
    learn = tmp_path / "learnings"
    learn.mkdir()
    data = dashboard.collect(state_path=state, events_dir=ev, inbox=tmp_path / "none", learnings_dir=learn, now=DAY)
    assert data["sources"]["outcomes"] is False
    html = dashboard.render(data)
    assert "sin datos sincronizados" in html and "no significa cero actividad" in html
    assert "0 archivadas" in html and "0 aprendizajes registrados" in html
    assert "<b>0</b><span class='mut'>submitted</span>" not in html
    # after a holder's sync with zero proposals, 0 is a real zero
    EventLog(ev).append([Event(ts=DAY, producer="sam-sync", type="sync_completed", profile="sam",
                               payload={"source": "upwork_proposals", "count": 0, "key": "sam:2026-12-11"})])
    data = dashboard.collect(state_path=state, events_dir=ev, inbox=tmp_path / "none", learnings_dir=learn, now=DAY)
    html = dashboard.render(data)
    assert data["sources"]["outcomes"] is True and data["last_sync"] == {"sam": "2026-12-11T15:00+00:00"}
    assert "<b>0</b><span class='mut'>submitted</span>" in html and "Última sincronización" in html


def test_dashboard_without_state_says_unsynced_not_zero(tmp_path):
    html = dashboard.render(dashboard.collect(inbox=tmp_path / "none", now=DAY))
    assert "no se leyó el estado" in html and "0 archivadas" not in html
