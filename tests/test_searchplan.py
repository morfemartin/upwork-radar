import json
import shutil
from datetime import datetime, timedelta, timezone

import yaml
from typer.testing import CliRunner

from radar.cli import app
from radar.contracts import ProfileContext
from radar.searchplan import propose_searches, recommend_cadence, run_yield, to_yaml

from .conftest import ROOT

runner = CliRunner()
CFG = str(ROOT / "examples" / "config")

RAF = {"person": "rafnel", "positioning": [
    {"kind": "core", "lanes": ["motion_ui", "web"], "weight": 0.8, "min_budget": 1000},
    {"kind": "expansion", "lanes": ["ai_systems"], "weight": 0.2, "exploratory": True}]}


def test_propose_core_expansion_and_discovery(cfg):
    plan = propose_searches([ProfileContext(**RAF)], cfg)
    assert all(p["status"] == "proposed" for p in plan)
    core = [p for p in plan if p["line"] == "core"]
    assert core and all(p["params"]["sort"] == "recency" and p["params"]["budget_min"] == 1000
                        and p["params"]["verified_payment_only"] and p["params"]["proposals_max"] == 15
                        for p in core)
    exp = [p for p in plan if p["line"] == "expansion"]
    assert exp and all("exploratory" in p["tags"] and p["params"]["limit"] == 5
                       and p["params"]["client_hires_min"] == 1 for p in exp)
    assert exp[0]["params"]["query"] == "ai systems"          # lane not configured: lane name as query
    disc = [p for p in plan if p["line"] == "discovery"]
    assert not any(p["lane"] in ("motion_ui", "web") for p in disc)
    assert not any("combo" in p["tags"] for p in disc)          # no agency given: no combo discovery
    text = to_yaml(plan)
    assert "Nothing here is active" in text and yaml.safe_load(text)["status"] == "proposed"


def test_discovery_comes_from_real_agency_combos_only(cfg):
    from radar.contracts import AgencyContext
    agency = AgencyContext(agency="x", members=["rafnel", "martin"], combos=[
        {"id": "saas_launch", "members": ["rafnel", "martin"], "lanes": ["motion_ui", "web"],
         "level": "demonstrated", "queries": ["saas launch video"]},
        {"id": "ai_ops", "members": ["rafnel"], "lanes": ["ai_systems"], "level": "strategic",
         "queries": ["ai agents"]}])
    plan = propose_searches([ProfileContext(**RAF)], cfg, agency=agency)
    combos = [p for p in plan if "combo" in p["tags"]]
    assert [p["params"]["query"] for p in combos] == ["saas launch video"]     # strategic combos not searched
    assert combos[0]["for"] == ["rafnel", "martin"]


def test_exploratory_queries_come_from_lanes_exploratory_file(tmp_path):
    from radar.config import load_config
    dst = tmp_path / "cfg"
    shutil.copytree(ROOT / "examples" / "config", dst)
    (dst / "lanes.exploratory.yaml").write_text(yaml.safe_dump({"lanes": {"ai_systems": {
        "label": "AI", "priority": 0.5, "terms": {"agent orchestration": 5, "ai agent": 4, "ai agents": 4}}}}))
    plan = propose_searches([ProfileContext(**RAF)], load_config(dst))
    assert [p["params"]["query"] for p in plan if p["line"] == "expansion"] == ["agent orchestration", "ai agent"]


def test_same_search_for_two_people_is_merged(cfg):
    other = {**RAF, "person": "martin"}
    plan = propose_searches([ProfileContext(**RAF), ProfileContext(**other)], cfg)
    core = [p for p in plan if p["line"] == "core"]
    assert all(p["for"] == ["martin", "rafnel"] for p in core)


def test_propose_command(tmp_path):
    ctx = tmp_path / "profiles"
    ctx.mkdir()
    (ctx / "rafnel.yaml").write_text(yaml.safe_dump(RAF))
    (ctx / "agency.yaml").write_text(yaml.safe_dump({"agency": "x", "members": []}))
    out = tmp_path / "searches.proposed.yaml"
    r = runner.invoke(app, ["search", "propose", "--contexts", str(ctx), "-c", CFG, "--out", str(out)])
    assert r.exit_code == 0, r.stdout
    assert yaml.safe_load(out.read_text())["searches"]


def _fake_inbox(tmp_path):
    inbox = tmp_path / "inbox"
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    for i in range(8):
        t = t0 + timedelta(hours=3 * i)
        d = inbox / t.strftime("%Y%m%dT%H%M%SZ")
        d.mkdir(parents=True)
        jobs = [{"id": f"{i}-{k}", "published": (t - timedelta(hours=2)).isoformat()}
                for k in range(10 if 12 <= t.hour < 18 else 2)]
        (d / "jobs.json").write_text(json.dumps(jobs))
        (d / "scored.json").write_text(json.dumps([{"job": j, "passes": k == 0} for k, j in enumerate(jobs)]))
        (d / "sources.json").write_text(json.dumps({j["id"]: [{"search_id": "01_motion", "run": d.name}]
                                                    for j in jobs}))
    (inbox / "20261116T-rewrite").mkdir()
    return inbox


def test_yield_and_cadence_within_bounds(tmp_path):
    y = run_yield(_fake_inbox(tmp_path))
    g = y["global"]
    assert g["runs"] == 8 and g["median_gap_h"] == 3.0 and g["median_passing_age_h"] == 2.0
    assert y["searches"]["01_motion"]["passing"] == 8
    rec = recommend_cadence(y)
    every = {b["bucket"]: b["every_hours"] for b in rec["buckets"]}
    assert all(1 <= v <= 6 for v in every.values())
    assert every["12-18"] <= every["00-06"]          # busier bucket polled at least as often
    assert "aprobación" in rec["note"]


def test_yield_command(tmp_path):
    r = runner.invoke(app, ["search", "yield", str(_fake_inbox(tmp_path))])
    assert r.exit_code == 0, r.stdout
    assert "cada" in r.stdout
