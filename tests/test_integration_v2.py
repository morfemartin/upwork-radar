"""End-to-end with every v2 flag on (drafting and sending stay locked off): two runs on the same day.

score -> brief -> notify (Slack post mocked) -> track -> dashboard, checking that
* the exploratory lane's daily cap holds across runs (ledger in the state file),
* a client's repost in the second run is recognised from the first run's registry,
* review alerts go out without briefs or drafts,
* the dashboard shows post-publication stages as "sin datos sincronizados" until a holder syncs.
"""

import json
import shutil
from datetime import datetime, timedelta, timezone

from typer.testing import CliRunner

from radar import quota
from radar.cli import app
from radar.models import Client, Job
from radar.state import State

from .conftest import ROOT

runner = CliRunner()
AI_DESC = "Build AI agents, workflow automation, an internal tool and a business intelligence dashboard with LLM."
MOTION_DESC = "Motion graphics product video, UI animation of our SaaS dashboard, launch video 60s."


def _client(spent, reviews=20, country="United States"):
    return Client(country=country, payment_verified=True, total_spent=spent, rating=4.9, total_reviews=reviews,
                  jobs_posted=12, hires=8, hire_rate=70)


def _ai(jid, title, spent):
    return Job(id=jid, title=title, description=AI_DESC, budget_fixed=3000, job_type="fixed",
               published=datetime.now(timezone.utc) - timedelta(hours=2), has_details=True, client=_client(spent))


def _motion(jid, title):
    return Job(id=jid, title=title, description=MOTION_DESC, budget_fixed=2500, job_type="fixed",
               published=datetime.now(timezone.utc) - timedelta(hours=1), has_details=True,
               client=_client(8000, reviews=6, country="Canada"))


def _run(inbox, name, jobs):
    run = inbox / name
    run.mkdir(parents=True)
    (run / "jobs.json").write_text(json.dumps([j.model_dump(mode="json") for j in jobs]))
    return run


def test_two_runs_same_day_end_to_end(tmp_path, monkeypatch):
    import radar.cli as cli
    shutil.copytree(ROOT / "examples" / "config_v2", tmp_path / "cfg" / "config_v2")
    shutil.copytree(ROOT / "examples" / "knowledge", tmp_path / "cfg" / "knowledge")
    cfg = str(tmp_path / "cfg" / "config_v2")
    state, inbox, out = str(tmp_path / "seen.json"), tmp_path / "inbox", tmp_path / "proposals"
    posts = []
    monkeypatch.setattr(cli, "post", lambda m: posts.append(m))
    today = datetime.now(timezone.utc).strftime("%Y%m%dT")

    def cycle(run):
        for cmd in (["score", str(run), "-c", cfg, "--state", state],
                    ["brief", str(run), "--out", str(out), "-c", cfg],
                    ["notify", str(run), "-c", cfg, "--state", state]):
            r = runner.invoke(app, cmd)
            assert r.exit_code == 0, (cmd, r.stdout, r.exception)

    run1 = _run(inbox, today + "080000Z", [
        _ai("ai0", "AI agent business intelligence dashboard for sales", 2500),
        _ai("ai1", "AI automation business intelligence dashboard for finance", 250000),
        _motion("m1", "Product launch video for our SaaS app"),
    ])
    cycle(run1)
    st = State(state)
    day = datetime.now(timezone.utc).date().isoformat()
    assert quota.used(st, "ai_systems", day=day, mode="exploratory") == 2
    assert st.seen["m1"]["stage"] in ("announced", "published")
    assert {st.seen[j]["stage"] for j in ("ai0", "ai1")} == {"review_alerted"}
    n_posts = len(posts)
    # one brief message + ONE digest carrying both review items
    assert n_posts == 2 and sum("2 oportunidades para revisión" in p["text"] for p in posts) == 1
    assert not out.exists() or not [p for p in out.rglob("*") if "ai" in p.name]   # no briefs for reviews

    run2 = _run(inbox, today + "110000Z", [
        _ai("ai2", "Internal tool: AI agent business intelligence dashboard", 60000),
        _motion("m2", "SaaS app product launch video"),                      # same client reposts m1
    ])
    cycle(run2)
    scored = {s["job"]["id"]: s for s in json.loads((run2 / "scored.json").read_text())}
    assert scored["ai2"]["policy"]["verdict"] == "reject"
    assert any("tope diario exploratorio" in k for k in scored["ai2"]["knockouts"])
    assert scored["m2"]["reposted_from"] == ["m1"]
    assert any("republicación" in r for r in scored["m2"]["risk_reasons"])
    assert not any("ai2" in p["text"] for p in posts[n_posts:])
    assert quota.used(State(state), "ai_systems", day=day, mode="exploratory") == 2

    # tracking + dashboard: nothing synced from Upwork yet
    r = runner.invoke(app, ["track", "status", "--state", state])
    assert r.exit_code == 0
    html_path = tmp_path / "dash" / "index.html"
    r = runner.invoke(app, ["dash", "build", "--out", str(html_path), "--state", state,
                            "--inbox", str(inbox), "--learnings", str(tmp_path / "none")])
    assert r.exit_code == 0, r.stdout
    html = html_path.read_text()
    assert "sin datos sincronizados" in html
    assert "Product launch video" not in html and "business intelligence dashboard" not in html   # no client text
    # drafting and sending stay locked
    assert "auto_draft" not in (tmp_path / "cfg" / "config_v2" / "features.yaml").read_text()
