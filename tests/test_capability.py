from pathlib import Path

import pytest

from radar import capability as capmod
from radar.brief import render
from radar.config import load_config
from radar.contracts import ProfileContext
from radar.models import Job, LaneHit
from radar.score import score_all

from .conftest import ROOT

V2 = ROOT / "examples" / "config_v2"
W = capmod.DEFAULT_LEVEL_WEIGHTS


@pytest.fixture(scope="module")
def cfg2():
    return load_config(V2)


@pytest.fixture(scope="module")
def ctxs(cfg2):
    return capmod.load_contexts(cfg2)


def test_contexts_load_people_agency_and_owners(ctxs):
    assert set(ctxs.profiles) == {"alex", "sam"}
    assert ctxs.agency.combos[0].id == "brand-to-store"
    assert ctxs.owner("alex_freelancer") == "alex"
    assert ctxs.owner("studio_agency") is None          # agency identities use collective capability


def test_no_context_dir_means_no_contexts(cfg):
    assert capmod.load_contexts(cfg) is None


def test_history_does_not_cap_positioning():
    # no contracts at all in motion_ui, but a core line: still a real fit
    ctx = ProfileContext(person="p", positioning=[{"kind": "core", "lanes": ["motion_ui"], "weight": 1.0}])
    f = capmod.lane_fit(ctx, "motion_ui", W)
    assert f.value >= 0.5 and f.level == "strategic" and f.line == "core"


def test_evidence_level_is_the_strongest_proof_not_the_positioning():
    ctx = ProfileContext(person="p",
                         credibility={"painting": {"contracts": 9, "reviews": 8, "avg_rating": 5.0}},
                         capability={"motion_ui": {"level": "demonstrated", "evidence": ["a", "b"]}},
                         positioning=[{"kind": "core", "lanes": ["motion_ui"], "weight": 0.8}])
    assert capmod.lane_fit(ctx, "painting", W).level == "validated"
    m = capmod.lane_fit(ctx, "motion_ui", W)
    assert m.level == "demonstrated" and m.value > 0.75 * 0.9
    assert capmod.lane_fit(ctx, "techpack", W).value == 0.0


def test_capability_fit_weights_lanes_and_reports_spanish_level(ctxs):
    lanes = [LaneHit(lane="motion_ui", strength=0.8, terms=[]), LaneHit(lane="branding", strength=0.4, terms=[])]
    f = capmod.capability_fit(lanes, ctxs.profiles["alex"], W)
    assert 0 < f["value"] <= 1 and f["level_es"] == "capacidad demostrada"
    assert set(f["per_lane"]) == {"motion_ui", "branding"}


def test_collective_fit_picks_best_member_per_lane(ctxs):
    lanes = [LaneHit(lane="techpack", strength=0.7, terms=[]), LaneHit(lane="branding", strength=0.5, terms=[])]
    f = capmod.collective_fit(lanes, ctxs)
    assert f["per_lane"]["techpack"]["person"] == "sam"
    assert f["per_lane"]["branding"]["person"] == "alex"


def test_combo_prefers_known_case_then_ad_hoc(ctxs):
    known = capmod.suggest_combo([LaneHit(lane="branding", strength=0.6, terms=[]),
                                  LaneHit(lane="techpack", strength=0.5, terms=[])], ctxs)
    assert known["id"] == "brand-to-store" and known["level"] == "demonstrated"
    adhoc = capmod.suggest_combo([LaneHit(lane="painting", strength=0.6, terms=[]),
                                  LaneHit(lane="ai_systems", strength=0.5, terms=[])], ctxs)
    assert adhoc["id"] == "ad-hoc" and adhoc["members"] == ["alex", "sam"]
    assert capmod.suggest_combo([LaneHit(lane="web", strength=0.6, terms=[])], ctxs) is None


def test_v2_scoring_attaches_intelligence(cfg2, jobs, now):
    scored = {s.job.id: s for s in score_all(list(jobs.values()), cfg2, now)}
    s = scored["1001"]
    assert s.policy.verdict == "pass" and s.passes
    assert {f.name for f in s.factors} >= {"capability_fit", "commercial_potential", "client_risk"}
    assert s.capability["level"] in ("validated", "demonstrated", "strategic")
    assert s.portfolio_matches and s.portfolio_matches[0]["id"] == "saas-launch-video"
    assert all(s.passes == (s.policy.verdict == "pass") for s in scored.values())


def test_portfolio_matches_respect_identity_restrictions(cfg2, jobs, now):
    from radar.score import portfolio_matches
    restricted = [i.id for i in cfg2.portfolio.items if i.identities]
    for s in score_all(list(jobs.values()), cfg2, now):
        for m in s.portfolio_matches:
            item = cfg2.portfolio.get(m["id"])
            assert not item.identities or s.identity in item.identities
    assert isinstance(restricted, list)
    assert portfolio_matches(Job(id="z", title="plumbing"), [], cfg2, None, None) == []


def test_exploratory_lane_never_passes(cfg2, now):
    job = Job(id="x1", title="AI automation agent for our sales team",
              description="Build an AI agent and workflow automation with an internal tool dashboard. LLM based.",
              job_type="fixed", budget_fixed=5000, published=now, has_details=True,
              client={"country": "United States", "payment_verified": True, "total_spent": 50000,
                      "jobs_posted": 10, "hire_rate": 80, "rating": 5.0, "total_reviews": 5})
    s = score_all([job], cfg2, now)[0]
    assert s.primary_lane == "ai_systems"
    assert not s.passes and s.policy.verdict in ("review", "reject")
    assert s.policy.lane_mode == "exploratory"


def test_exploratory_cap_per_run(cfg2, now):
    def job(i):
        return Job(id=f"e{i}", title="AI automation agent", description="AI agent, workflow automation, LLM, dashboard",
                   job_type="fixed", budget_fixed=5000, published=now, has_details=True,
                   client={"country": "United States", "payment_verified": True, "total_spent": 50000,
                           "jobs_posted": 10, "hire_rate": 80})
    scored = score_all([job(i) for i in range(5)], cfg2, now)
    reviews = [s for s in scored if s.policy.verdict == "review"]
    assert len(reviews) <= 2


def test_brief_renders_intelligence_only_when_present(cfg, cfg2, jobs, now):
    s1 = [s for s in score_all(list(jobs.values()), cfg, now) if s.job.id == "1001"][0]
    assert "3b. Inteligencia" not in render(s1, cfg)
    s2 = [s for s in score_all(list(jobs.values()), cfg2, now) if s.job.id == "1001"][0]
    md = render(s2, cfg2)
    assert "3b. Inteligencia" in md and "Veredicto: **PASA**" in md and "Portafolio citable" in md


def test_old_scored_json_still_loads():
    from radar.models import ScoredJob
    s = ScoredJob(job=Job(id="1", title="t"))
    assert s.policy is None and s.portfolio_matches == []


def test_cli_explain_and_profile_diff(tmp_path, monkeypatch):
    import shutil
    from typer.testing import CliRunner
    from radar.cli import app
    runner = CliRunner()
    inbox = tmp_path / "20261115T190000Z"
    shutil.copytree(ROOT / "tests" / "fixtures" / "raw", inbox / "raw")
    assert runner.invoke(app, ["ingest", str(inbox)]).exit_code == 0
    r = runner.invoke(app, ["explain", str(inbox), "1001", "-c", str(V2)])
    assert r.exit_code == 0 and "veredicto pass" in r.stdout and "capacidad:" in r.stdout
    assert runner.invoke(app, ["explain", str(inbox), "nope", "-c", str(V2)]).exit_code == 1
    before = (V2 / "profiles.yaml").read_text()
    r = runner.invoke(app, ["profile-diff", str(ROOT / "examples" / "knowledge" / "profiles"), "-c", str(V2)])
    assert r.exit_code == 0 and "PROPUESTA" in r.stdout and "No se modificó ningún archivo" in r.stdout
    assert "alex_freelancer.lane_strength.motion_ui" in r.stdout
    assert (V2 / "profiles.yaml").read_text() == before
