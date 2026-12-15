"""Startup mode: country values and restricted countries, new-client penalty, earning upside,
ranking by expected value, track-record affinity, proposal archive."""

from pathlib import Path

from typer.testing import CliRunner

from radar import references
from radar.cli import app
from radar.config import CountriesConfig, TrackItem, TrackRecordConfig, UpsideConfig
from radar.events import EventLog
from radar.score import best_analog, expected_pay, rank_key, score_all, score_job, track_match

runner = CliRunner()


def _cfg(cfg, **weights):
    c = cfg.model_copy(deep=True)
    c.countries = CountriesConfig(
        values={1.0: ["United States", "China"], 0.85: ["United Arab Emirates"], 0.5: ["Spain"],
                0.3: ["India"], 0.05: ["Mexico"]},
        default_value=0.4, banned=["Nigeria"], restricted=["Mexico"],
        aliases={"USA": "United States", "CN": "China"})
    for k, v in weights.items():
        setattr(c.weights, k, v)
    return c


def _job(jobs, jid="1001", **client):
    j = jobs[jid].model_copy(deep=True)
    for k, v in client.items():
        setattr(j.client, k, v)
    return j


def test_country_values_china_top_india_not_banned(jobs, cfg, now):
    c = _cfg(cfg)
    assert c.countries.value("CN") == 1.0 and c.countries.value("USA") == 1.0
    assert c.countries.value("Kenya") == 0.4 and c.countries.value(None) == 0.4
    us = score_job(_job(jobs, country="United States"), c, now)
    india = score_job(_job(jobs, country="India"), c, now)
    assert not any("país descartado" in k for k in india.knockouts)
    assert india.score < us.score
    assert any("descartado" in k for k in score_job(_job(jobs, country="Nigeria"), c, now).knockouts)


def test_v1_tiers_unchanged_without_values(cfg):
    assert cfg.countries.value("United States") == 1.0
    assert abs(cfg.countries.value("Spain") - 1 / 3) < 1e-9


def test_restricted_country_rejected_unless_exceptional(jobs, cfg, now):
    c = _cfg(cfg)
    sj = score_job(_job(jobs, country="Mexico"), c, now)
    assert any("país restringido" in k for k in sj.knockouts) and not sj.passes
    c.policy.exceptional_fit = 0.0                 # any fit counts as exceptional
    c.countries.restricted_min_score = 0.0
    sj = score_job(_job(jobs, country="Mexico"), c, now)
    assert not any("país restringido" in k for k in sj.knockouts)
    assert any("encaje excepcional" in w for w in sj.warnings)


def test_new_client_is_penalised_not_rejected(jobs, cfg, now):
    c = _cfg(cfg, new_client_penalty=6.0)
    old = score_job(_job(jobs, jobs_posted=20), c, now)
    new = score_job(_job(jobs, jobs_posted=1), c, now)
    assert not new.knockouts
    assert new.score < old.score
    assert any("cliente nuevo" in w and "−6" in w for w in new.warnings)


def test_upside_lifts_small_budget_with_potential(jobs, cfg, now):
    c = _cfg(cfg)
    c.weights.upside = UpsideConfig(terms=["ongoing", "long-term"], terms_multiplier=2.0,
                                    big_spender_usd=10000, big_spender_multiplier=1.5, cap=3.0)
    j = _job(jobs, total_spent=50000)
    j.job_type, j.budget_fixed = "fixed", 500
    j.description += "\nThis is an ongoing collaboration."
    assert expected_pay(j, c) == 500 * 3.0          # 2.0 x 1.5 = 3.0, at the cap
    sj = score_job(j, c, now)
    assert any("potencial" in f.note for f in sj.factors if f.name == "pay_size")
    c.weights.upside = None
    assert expected_pay(j, c) == 500


def test_rank_by_expected_value(jobs, cfg, now):
    c = _cfg(cfg, rank_by="expected_value")
    ranked = score_all(list(jobs.values()), c, now)
    for a, b in zip(ranked, ranked[1:]):
        if (a.passes, bool(a.knockouts)) == (b.passes, bool(b.knockouts)):
            assert rank_key(a, c) >= rank_key(b, c)
    assert rank_key(ranked[0], _cfg(cfg)) == ranked[0].score      # default stays score


def test_track_record_affinity_raises_fit_but_analog_stays_portfolio(jobs, cfg, now):
    c = _cfg(cfg)
    c.portfolio.items = [i for i in c.portfolio.items if "motion_ui" not in i.lanes]   # weak portfolio
    j = _job(jobs, country="United States")
    base_fit, base_id = best_analog(j, score_job(j, c, now).lanes, c)
    c.track_record = TrackRecordConfig(items=[TrackItem(
        id="saas-launch", lanes=["motion_ui"], tags=["saas", "dashboard", "launch video", "ui"],
        industry=["logistics"], country="United States", outcome="rehired")])
    lanes = score_job(j, c, now).lanes
    tv, tid = track_match(j, lanes, c)
    assert tid == "saas-launch" and tv > base_fit
    fit, analog = best_analog(j, lanes, c)
    assert fit == tv and analog == base_id         # lint R7: the citable analog is a portfolio piece
    other_line = TrackRecordConfig(items=[TrackItem(id="x", lanes=["painting"], tags=["saas"])])
    c.track_record = other_line
    assert track_match(j, lanes, c) == (0.0, None)


def _write(d: Path, name: str, **fm):
    body = fm.pop("body", "Hi there, short proposal.")
    lines = ["---"] + [f"{k}: {v!r}" if isinstance(v, str) else f"{k}: {v}" for k, v in fm.items()] + ["---", body]
    (d / name).write_text("\n".join(lines), encoding="utf-8")


def test_proposal_archive_references_and_events(tmp_path):
    d = tmp_path / "archive"
    d.mkdir()
    _write(d, "a.md", job_id="1", title="SaaS launch video with dashboard UI animation", lane="motion_ui",
           identity="rafnel_freelancer", submitted="2026-11-20", outcome="interview")
    _write(d, "b.md", job_id="2", title="Watercolor pet portrait", lane="painting",
           identity="martin_freelancer", submitted="2026-11-21", outcome="won")
    _write(d, "c.md", job_id="3", title="Explainer video for SaaS product", lane="motion_ui",
           submitted="2026-11-22", outcome="no_reply")
    arch = references.load(d)
    refs = references.similar("Launch video for our SaaS dashboard", "motion_ui", arch)
    assert [r["job_id"] for r in refs][:2] == ["1", "3"]
    evs = references.to_events(arch)
    assert {e.type for e in evs} == {"proposal_submitted", "interview", "won", "no_reply"}
    log = tmp_path / "events"
    r = runner.invoke(app, ["proposals", "import", str(d), "--events", str(log)])
    assert r.exit_code == 0 and "6 eventos nuevos" in r.stdout, r.stdout
    r = runner.invoke(app, ["proposals", "import", str(d), "--events", str(log)])
    assert "0 eventos nuevos" in r.stdout                   # idempotent
    assert len(list(EventLog(log).read())) == 6
    r = runner.invoke(app, ["proposals", "stats", str(d)])
    assert "motion_ui" in r.stdout and "1 entrevista/ganada" in r.stdout


def test_brief_cites_archive_references(jobs, cfg, now, tmp_path):
    from radar.brief import render
    d = tmp_path / "archive"
    d.mkdir()
    _write(d, "a.md", job_id="1", title="SaaS launch video with dashboard UI animation", lane="motion_ui",
           submitted="2026-11-20", outcome="won", body="Your dashboard deserves a launch film.")
    c = cfg.model_copy(deep=True)
    c.features.proposals_dir = str(d)
    sj = score_job(jobs["1001"], c, now)
    text = render(sj, c)
    assert "Propuestas de referencia" in text and "dashboard deserves" in text
    c.features.proposals_dir = None
    assert "Propuestas de referencia" not in render(sj, c)
