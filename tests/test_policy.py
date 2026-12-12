from radar.config import PolicyConfig, load_config
from radar.models import Job, LaneHit, ScoredJob
from radar.policy import cap_exploratory, decide

from .conftest import ROOT


def _cfg(**policy):
    cfg = load_config(ROOT / "examples" / "config").model_copy(deep=True)
    cfg.policy = PolicyConfig(**policy)
    return cfg


def _sj(score=80, lane="motion_ui", ko=(), risk=None, **job):
    job.setdefault("has_details", True)
    return ScoredJob(job=Job(id="1", title="t", **job), score=score, knockouts=list(ko), risk=risk,
                     lanes=[LaneHit(lane=lane, strength=0.8, terms=[])])


POL = dict(version="t1", lanes={"motion_ui": {"min_fixed": 400, "review_fixed": 1000, "min_rate": 30,
                                              "review_rate": 45, "max_proposals": 50, "review_proposals": 20}})


def test_floors_are_protection():
    cfg = _cfg(**POL)
    assert decide(_sj(budget_fixed=300), cfg, None, False).verdict == "reject"
    assert decide(_sj(budget_fixed=700), cfg, None, False).verdict == "review"
    d = decide(_sj(budget_fixed=2000), cfg, None, False)
    assert d.verdict == "pass" and d.policy_version == "t1" and d.lane_mode == "legacy"
    assert decide(_sj(rate_max=25), cfg, None, False).verdict == "reject"
    assert decide(_sj(rate_max=40), cfg, None, False).verdict == "review"


def test_missing_budget_or_details_is_unknown():
    cfg = _cfg(**POL)
    assert decide(_sj(), cfg, None, False).verdict == "unknown"
    assert decide(_sj(budget_fixed=2000, has_details=False), cfg, None, False).verdict == "unknown"


def test_crowding_with_exceptional_fit_override():
    cfg = _cfg(**POL)
    crowded = dict(budget_fixed=2000, activity={"proposals": 80})
    assert decide(_sj(**crowded), cfg, 0.5, False).verdict == "reject"
    assert decide(_sj(**crowded), cfg, 0.95, False).verdict == "review"
    assert decide(_sj(budget_fixed=2000, activity={"proposals": 30}), cfg, 0.5, False).verdict == "review"


def test_client_rating_and_risk():
    cfg = _cfg(**POL)
    assert decide(_sj(budget_fixed=2000, client={"rating": 2.7, "total_reviews": 6}), cfg, None, False).verdict == "reject"
    assert decide(_sj(budget_fixed=2000, client={"rating": 4.2, "total_reviews": 6}), cfg, None, False).verdict == "review"
    assert decide(_sj(budget_fixed=2000, risk=0.8), cfg, None, False).verdict == "reject"
    assert decide(_sj(budget_fixed=2000, risk=0.5), cfg, None, False).verdict == "review"


def test_knockouts_and_low_score_reject():
    cfg = _cfg(**POL)
    assert decide(_sj(budget_fixed=2000, ko=["pago no verificado"]), cfg, None, False).verdict == "reject"
    assert decide(_sj(score=30, budget_fixed=2000), cfg, None, False).verdict == "reject"
    assert decide(_sj(score=55, budget_fixed=2000), cfg, None, False).verdict == "review"


def test_exploratory_never_passes_and_is_capped():
    cfg = _cfg(**POL)
    d = decide(_sj(budget_fixed=5000), cfg, 0.8, True)
    assert d.verdict == "review" and d.lane_mode == "exploratory"
    batch = [_sj(score=90 - i, budget_fixed=5000) for i in range(4)]
    for s in batch:
        s.policy = decide(s, cfg, 0.8, True)
    cap_exploratory(batch, 2)
    assert [s.policy.verdict for s in batch] == ["review", "review", "reject", "reject"]


def test_disabled_lane_rejects():
    cfg = _cfg(version="t2", lanes={"motion_ui": {"disabled": True}})
    d = decide(_sj(budget_fixed=5000), cfg, None, False)
    assert d.verdict == "reject" and any("desactivada" in r for r in d.reasons)
