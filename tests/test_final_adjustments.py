"""Final pre-deployment adjustments: main deliverable, per-person policy, personal-profile routing,
fair repost handling, review digest and caps that survive restarts."""

import shutil
from datetime import datetime, timedelta, timezone

import yaml
from typer.testing import CliRunner

from radar import quota, reposts
from radar.cli import app
from radar.clients import risk_index
from radar.config import load_config
from radar.contracts import PolicyDecision
from radar.lanes import classify, main_deliverable
from radar.models import Activity, Client, Job, LaneHit, ScoredJob
from radar.notify import build_review_digest
from radar.policy import decide, profile_floor_knockouts, proposals_estimate
from radar.policy_audit import DIFF, audit
from radar.state import State

from .conftest import ROOT

runner = CliRunner()
DAY = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)


def _cfg(tmp_path, policy_profiles=None, deliverables=None):
    dst = tmp_path / "c" / "config_v2"
    shutil.copytree(ROOT / "examples" / "config_v2", dst)
    shutil.copytree(ROOT / "examples" / "knowledge", tmp_path / "c" / "knowledge")
    if policy_profiles:
        pol = yaml.safe_load((dst / "policy.yaml").read_text())
        pol["profiles"] = policy_profiles
        (dst / "policy.yaml").write_text(yaml.safe_dump(pol))
    if deliverables:
        lanes = yaml.safe_load((dst / "lanes.yaml").read_text())
        lanes["deliverables"] = deliverables
        (dst / "lanes.yaml").write_text(yaml.safe_dump(lanes))
    return dst


# --------------------------------------------------------------------------- main deliverable

DELIVERABLES = {"logo": "branding", "logotype": "branding", "wordmark": "branding", "tech pack": "techpack",
                "logo animation": "motion_ui", "explainer video": "motion_ui", "painting": "painting"}


def test_logo_is_branding_even_with_apparel_words(tmp_path):
    cfg = load_config(_cfg(tmp_path, deliverables=DELIVERABLES))
    logo = Job(id="l1", title="Clothing Brand Logo and Brand Design",
               description="Logo for our streetwear clothing brand: hoodies, tees, apparel tech pack later.")
    lanes = classify(logo, cfg.lanes)
    assert lanes[0].lane == "branding" and lanes[0].terms[0] == "entregable: logo"
    assert any(h.lane == "techpack" for h in lanes)                  # the topic stays, as secondary
    tp = Job(id="t1", title="Tech pack for a hoodie with logo placement",
             description="Tech pack, measurements and logo placement for our apparel brand.")
    assert classify(tp, cfg.lanes)[0].lane == "techpack"             # earliest deliverable wins
    assert main_deliverable("logo animation for our app", cfg.lanes) == ("logo animation", "motion_ui")


def test_deliverable_never_creates_a_match_outside_our_lanes(tmp_path):
    cfg = load_config(_cfg(tmp_path, deliverables=DELIVERABLES))
    assert classify(Job(id="x", title="Logo", description=""), cfg.lanes)[0].lane == "branding"
    assert classify(Job(id="y", title="Plumbing repairs", description="kitchen sink"), cfg.lanes) == []


# --------------------------------------------------------------------------- per-person policy

SAM = {"sam": {"motion_ui": {"min_fixed": 1000, "review_fixed": 1000, "min_rate": 35, "review_rate": 50,
                             "max_proposals": 15, "review_proposals": 9}}}


def _sj(lane, assignee, **job):
    return ScoredJob(job=Job(id="j", title="t", has_details=True, **job), score=80, assignee=assignee,
                     lanes=[LaneHit(lane=lane, strength=1, terms=[])])


def test_person_policy_applies_only_to_that_person_and_lanes(tmp_path):
    cfg = load_config(_cfg(tmp_path, policy_profiles=SAM))
    assert profile_floor_knockouts(_sj("motion_ui", "sam", budget_fixed=800), cfg)
    assert profile_floor_knockouts(_sj("motion_ui", "sam", budget_fixed=1000), cfg) == []
    assert profile_floor_knockouts(_sj("motion_ui", "alex", budget_fixed=800), cfg) == []   # other person
    assert profile_floor_knockouts(_sj("painting", "sam", budget_fixed=100), cfg) == []     # other lane
    assert profile_floor_knockouts(_sj("motion_ui", "sam", rate_max=30), cfg)                # < $35/h
    assert cfg.policy.for_lane("motion_ui", "alex").min_fixed == 400                         # lane value


def test_person_policy_rate_and_competition_bands(tmp_path):
    cfg = load_config(_cfg(tmp_path, policy_profiles=SAM))

    def verdict(**job):
        sj = _sj("motion_ui", "sam", client=Client(rating=4.9, total_reviews=5), **job)
        return decide(sj, cfg, 0.8, False).verdict

    assert verdict(rate_max=60) == "pass"
    assert verdict(rate_max=40) == "review"                          # 35-49/h
    assert verdict(rate_max=30) == "reject"                          # < 35/h
    assert verdict(budget_fixed=2000, activity=Activity(proposals_tier="5 to 10")) == "pass"
    assert verdict(budget_fixed=2000, activity=Activity(proposals_tier="10 to 15")) == "review"
    assert verdict(budget_fixed=2000, activity=Activity(proposals_tier="15 to 20")) == "reject"
    assert verdict(budget_fixed=2000, activity=Activity(proposals=12)) == "review"
    assert proposals_estimate(Job(id="a", title="t", activity=Activity(proposals_tier="Less than 5"))) == 2.5
    assert proposals_estimate(Job(id="a", title="t", activity=Activity(proposals_tier="50+"))) == 50


def test_min_fit_sends_off_positioning_work_to_review(tmp_path):
    prof = {"sam": {"video_edit": {"min_fixed": 1000, "min_fit": 0.5}}}
    cfg = load_config(_cfg(tmp_path, policy_profiles=prof))
    sj = _sj("video_edit", "sam", budget_fixed=3000, client=Client(rating=4.9, total_reviews=5))
    assert decide(sj, cfg, 0.3, False).verdict == "review"
    assert decide(sj, cfg, 0.8, False).verdict == "pass"


# --------------------------------------------------------------------------- personal profile routing

def test_personal_profile_is_tagged_to_its_holder(tmp_path):
    from radar.route import route
    cfg = load_config(_cfg(tmp_path))
    cfg.profiles.holder_routing = True
    for lane in ("techpack", "web"):                  # even where lane_assignee says someone else
        sj = _sj(lane, None, budget_fixed=500)
        route(sj, 80, cfg, {"alex_freelancer": (1.0, "x"), "studio_agency": (0.0, "y")})
        assert sj.identity == "alex_freelancer" and sj.assignee == "alex"
    sj = _sj("techpack", None, budget_fixed=500)
    route(sj, 80, cfg, {"alex_freelancer": (0.0, "x"), "studio_agency": (1.0, "y")})
    assert sj.identity == "studio_agency" and sj.assignee == "sam"


def test_audit_flags_personal_profile_sent_by_someone_else(tmp_path):
    dst = _cfg(tmp_path)
    prof = yaml.safe_load((dst / "profiles.yaml").read_text())
    prof["identities"][0]["sender"] = "sam"                          # alex_freelancer sent by sam
    (dst / "profiles.yaml").write_text(yaml.safe_dump(prof))
    found = {(f.status, f.where) for f in audit(load_config(dst), {})}
    assert (DIFF, "profiles.yaml · alex_freelancer.sender") in found


# --------------------------------------------------------------------------- reposts: fair and quiet

def _client(hire_rate=None):
    return Client(country="United States", total_spent=12000, rating=4.9, total_reviews=14, jobs_posted=30,
                  hire_rate=hire_rate)


def test_repost_penalty_only_when_justified():
    j = Job(id="2", title="SaaS explainer video", client=_client(hire_rate=80))
    r_good, why = risk_index(j, reposted_from=["1"])
    assert r_good == risk_index(j)[0] and any("sin penalización" in w for w in why)
    j.client.hire_rate = 10
    assert risk_index(j, reposted_from=["1"])[0] > risk_index(j)[0]
    reg: dict = {}
    reposts.register(reg, Job(id="1", title="SaaS explainer video", client=_client()), "r", DAY - timedelta(days=45))
    assert reposts.detect(j, reg, DAY) == []                          # older than 30 days: a new need
    assert reposts.detect(j, reg, DAY - timedelta(days=40)) == ["1"]


def test_no_redundant_alert_for_a_repost_or_a_twin(tmp_path):
    st = State(tmp_path / "seen.json")
    st.mark("1", notified=True, stage="announced")
    rep = ScoredJob(job=Job(id="2", title="SaaS explainer video", client=_client()), passes=True, score=90,
                    reposted_from=["1"], lanes=[LaneHit(lane="motion_ui", strength=1, terms=[])])
    a = ScoredJob(job=Job(id="3", title="Shopify landing page redesign", client=_client()), passes=True, score=80)
    b = ScoredJob(job=Job(id="4", title="Landing page redesign for Shopify", client=_client()), passes=True, score=70)
    notes = reposts.dedupe([rep, a, b], st, quota._block)
    assert not rep.passes and "ya avisada" in rep.knockouts[0]
    assert a.passes and not b.passes and "casi igual a 3" in b.knockouts[0]
    assert len(notes) == 2


# --------------------------------------------------------------------------- review digest and caps

def _review(jid, score=50, lane="web"):
    return ScoredJob(job=Job(id=jid, title=f"job {jid}", url=f"https://x/{jid}"), score=score, assignee="sam",
                     identity="studio_agency", lanes=[LaneHit(lane=lane, strength=1, terms=[])],
                     policy=PolicyDecision(verdict="review", reasons=["review: fijo bajo"], policy_version="t"))


def test_review_digest_is_one_message(tmp_path):
    cfg = load_config(_cfg(tmp_path))
    msg = build_review_digest([_review("a"), _review("b"), _review("c")], cfg)
    assert "3 oportunidades para revisión" in msg["text"] and msg["text"].count("@Sam") == 1


def test_daily_review_cap_survives_restarts_and_counts_uncertain_posts(tmp_path):
    cfg = load_config(_cfg(tmp_path))
    p = tmp_path / "seen.json"
    st = State(p)
    for i in range(cfg.weights.max_review_per_day):
        quota.record(st, _review(f"r{i}"), cfg, "review", DAY)       # some may have been uncertain posts
    st.save()
    fresh = State(p)                                                  # a new process after a restart
    batch = [_review("new", score=99)]
    quota.apply(batch, fresh, cfg, DAY + timedelta(hours=5))
    assert batch[0].policy.verdict == "reject" and "tope diario de revisiones" in batch[0].knockouts[0]
    batch = [_review("tomorrow")]
    quota.apply(batch, fresh, cfg, DAY + timedelta(days=1))
    assert batch[0].policy.verdict == "review"


def test_uncertain_post_is_charged_to_the_ledger(tmp_path, monkeypatch):
    import radar.cli as cli
    from .test_contracts import _pipeline
    run, state = _pipeline(tmp_path, monkeypatch)

    def boom(msg):
        raise OSError("timeout")

    monkeypatch.setattr(cli, "post", boom)
    r = runner.invoke(app, ["notify", str(run), "-c", str(ROOT / "examples" / "config"), "--state", state])
    assert r.exit_code == 0
    assert quota.used(State(state), None) >= 1
