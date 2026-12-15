"""Competition already in play (interviews, invites) and the client's preferred freelancer location."""

from radar.config import EngagementConfig
from radar.ingest import merge_get
from radar.score import engagement, score_job

ENG = EngagementConfig(interview_points=1.5, interview_max_points=12, invite_points=0.5,
                       invite_max_points=6, unknown_answer_rate=0.5, home_countries=["Venezuela"],
                       preferred_elsewhere_points=8)


def _cfg(cfg, eng=ENG):
    c = cfg.model_copy(deep=True)
    c.weights.engagement = eng
    return c


def _job(jobs, jid="1001", **activity):
    j = jobs[jid].model_copy(deep=True)
    for k, v in activity.items():
        setattr(j.activity, k, v)
    return j


def test_without_engagement_nothing_changes(jobs, cfg, now):
    j = _job(jobs, invited_to_interview=17, invites_sent=20)
    j.preferred_countries, j.location_required = ["United States"], True
    assert engagement(j, cfg) == (0.0, [], [])
    sj = score_job(j, cfg, now)
    assert "ya entrevista a 17" in sj.warnings
    assert not any("solo acepta" in k for k in sj.knockouts)


def test_interviews_lower_score_and_probability(jobs, cfg, now):
    c = _cfg(cfg)
    base = score_job(_job(jobs), c, now)
    few = score_job(_job(jobs, invited_to_interview=2), c, now)
    many = score_job(_job(jobs, invited_to_interview=17), c, now)
    assert base.score > few.score > many.score
    assert base.probability > few.probability > many.probability
    assert any(w == "ya entrevista a 17 (−12 pts)" for w in many.warnings)   # capped
    assert not any(w == "ya entrevista a 17" for w in many.warnings)          # replaced, not doubled


def test_interviews_no_longer_saturate_at_three(jobs, cfg, now):
    c = _cfg(cfg)
    three = score_job(_job(jobs, invited_to_interview=3), c, now)
    eight = score_job(_job(jobs, invited_to_interview=8), c, now)
    assert eight.score < three.score
    v1_three = score_job(_job(jobs, invited_to_interview=3), cfg, now)
    v1_eight = score_job(_job(jobs, invited_to_interview=8), cfg, now)
    assert v1_eight.score == v1_three.score                                  # the 2.1.0 behaviour it fixes


def test_answered_invites_count_when_known(jobs, cfg):
    c = _cfg(cfg)
    pts, warn, _ = engagement(_job(jobs, invites_sent=10, unanswered_invites=8), c)
    assert pts == 1.0 and "respondieron 2" in warn[0]
    pts, warn, _ = engagement(_job(jobs, invites_sent=10, unanswered_invites=10), c)
    assert pts == 0.0


def test_unknown_answers_use_the_configured_share(jobs, cfg):
    c = _cfg(cfg)
    pts, warn, _ = engagement(_job(jobs, invites_sent=10), c)
    assert pts == 2.5 and "no dice cuántas respondieron" in warn[0]
    pts, _, _ = engagement(_job(jobs, invites_sent=60), c)
    assert pts == 6                                                           # capped


def test_preferred_location_elsewhere_costs_points(jobs, cfg, now):
    c = _cfg(cfg)
    j = _job(jobs)
    j.preferred_countries = ["United States"]
    sj = score_job(j, c, now)
    assert any("prefiere freelancers de United States (−8 pts)" == w for w in sj.warnings)
    assert sj.score < score_job(_job(jobs), c, now).score
    j.preferred_countries = ["United States", "Venezuela"]
    assert engagement(j, c)[0] == 0.0                                         # we are welcome


def test_required_location_elsewhere_is_a_knockout(jobs, cfg, now):
    c = _cfg(cfg)
    j = _job(jobs)
    j.preferred_countries, j.location_required = ["United States"], True
    sj = score_job(j, c, now)
    assert "solo acepta freelancers de United States" in sj.knockouts and not sj.passes


def test_no_home_countries_means_no_location_rule(jobs, cfg):
    c = _cfg(cfg, ENG.model_copy(update={"home_countries": []}))
    j = _job(jobs)
    j.preferred_countries, j.location_required = ["United States"], True
    assert engagement(j, c) == (0.0, [], [])


def test_ingest_reads_location_and_hidden_invites(jobs):
    detail = {
        "data": {"marketplaceJobPosting": {"id": "1001", "activityStat": {"jobActivity": {
            "invitesSent": 6, "totalInvitedToInterview": 2, "totalHired": 0, "totalOffered": 0}}}},
        "preferred_locations": {"countries": ["United States"], "location_required": False},
        "unanswered_invites_unavailable": True,
    }
    j = merge_get(jobs["1001"], detail)
    assert j.preferred_countries == ["United States"] and not j.location_required
    assert j.activity.invites_sent == 6 and j.activity.unanswered_invites is None
    detail["unanswered_invites_unavailable"] = False
    detail["unanswered_invites"] = 4
    detail["preferred_locations"]["location_required"] = True
    j = merge_get(jobs["1001"], detail)
    assert j.activity.unanswered_invites == 4 and j.location_required
