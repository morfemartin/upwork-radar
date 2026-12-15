"""features.slack_detail: briefs carry the full posting in Spanish and an analysis; notify posts them."""

import json
import re
import shutil
from pathlib import Path

from typer.testing import CliRunner

from radar.brief import AN_END, AN_START, TR_END, TR_START, detail_sections, unfilled
from radar.cli import app
from radar.lint import lint_text
from radar.notify import SLACK_SECTION_MAX, _chunks, build_detail
from radar.state import State

from .conftest import ROOT

runner = CliRunner()
CFG = ROOT / "examples" / "config"


def _cfg_dir(tmp_path, features="slack_detail: true\n"):
    d = tmp_path / "cfg"
    shutil.copytree(CFG, d)
    (d / "features.yaml").write_text(features)
    return d


def _briefs(tmp_path, monkeypatch, cfg_dir):
    import radar.filters as filters
    from .conftest import NOW
    monkeypatch.setattr(filters, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW)}))
    run = tmp_path / "inbox" / "r1"
    shutil.copytree(ROOT / "tests" / "fixtures" / "raw", run / "raw")
    state = str(tmp_path / "seen.json")
    for cmd in (["ingest", str(run)], ["score", str(run), "-c", str(cfg_dir), "--state", state],
                ["brief", str(run), "--out", str(tmp_path / "p"), "-c", str(cfg_dir)]):
        assert runner.invoke(app, cmd).exit_code == 0
    return run, state, json.loads((run / "briefs.json").read_text())


def _fill(path, name, text):
    p = Path(path)
    body = p.read_text()
    body = re.sub(rf"<!-- FILL:{name} -->\n.*?\n", text + "\n", body, count=1, flags=re.S)
    p.write_text(body)


def test_brief_has_detail_blocks_only_with_the_flag(tmp_path, monkeypatch):
    _, _, off = _briefs(tmp_path / "a", monkeypatch, _cfg_dir(tmp_path / "a", ""))
    assert TR_START not in Path(off["1001"]).read_text()
    _, _, on = _briefs(tmp_path / "b", monkeypatch, _cfg_dir(tmp_path / "b"))
    text = Path(on["1001"]).read_text()
    assert TR_START in text and AN_START in text
    assert detail_sections(text) is None                     # not filled yet
    assert "traduccion_es" not in unfilled(text) and "traduccion_es" in unfilled(text, include_detail=True)


def test_detail_blocks_never_block_lint_or_count_as_drafted(tmp_path, monkeypatch, cfg):
    _, _, b = _briefs(tmp_path, monkeypatch, _cfg_dir(tmp_path))
    errors = lint_text(Path(b["1001"]).read_text(), cfg).errors
    assert not any("traduccion_es" in e or "analisis_es" in e for e in errors)


def test_notify_posts_the_detail_after_the_alert(tmp_path, monkeypatch):
    import radar.cli as cli
    cfg_dir = _cfg_dir(tmp_path)
    run, state, b = _briefs(tmp_path, monkeypatch, cfg_dir)
    _fill(b["1001"], "traduccion_es", "Buscamos un diseñador de logos para nuestra marca de café.")
    _fill(b["1001"], "analisis_es", "Quiere una identidad completa; encaja con branding; riesgo: presupuesto justo.")
    posted = []
    monkeypatch.setattr(cli, "post", lambda m: posted.append(m))
    r = runner.invoke(app, ["notify", str(run), "-c", str(cfg_dir), "--state", state])
    assert r.exit_code == 0, r.stdout
    assert len(posted) == 2 and "propuesta en camino" in posted[0]["text"]
    detail = json.dumps(posted[1], ensure_ascii=False)
    assert "diseñador de logos" in detail and "Análisis" in detail
    assert State(state).seen["1001"]["detail_sent"] is True


def test_notify_without_detail_says_so_and_sends_only_the_alert(tmp_path, monkeypatch):
    import radar.cli as cli
    cfg_dir = _cfg_dir(tmp_path)
    run, state, _ = _briefs(tmp_path, monkeypatch, cfg_dir)
    posted = []
    monkeypatch.setattr(cli, "post", lambda m: posted.append(m))
    r = runner.invoke(app, ["notify", str(run), "-c", str(cfg_dir), "--state", state])
    assert len(posted) == 1 and "SIN DETALLE 1001" in r.stdout


def test_detail_is_blocked_when_the_proposal_was_drafted(tmp_path, monkeypatch):
    import radar.cli as cli
    cfg_dir = _cfg_dir(tmp_path)
    run, state, b = _briefs(tmp_path, monkeypatch, cfg_dir)
    _fill(b["1001"], "traduccion_es", "Traducción.")
    _fill(b["1001"], "analisis_es", "Análisis.")
    for name in re.findall(r"<!-- FILL:(\w+) -->", Path(b["1001"]).read_text()):
        _fill(b["1001"], name, "texto de propuesta")
    posted = []
    monkeypatch.setattr(cli, "post", lambda m: posted.append(m))
    r = runner.invoke(app, ["notify", str(run), "-c", str(cfg_dir), "--state", state])
    assert "BLOQUEADO detalle 1001" in r.stdout and len(posted) == 1


def test_detail_goes_in_the_alert_thread_with_the_bot(tmp_path, monkeypatch):
    import radar.cli as cli
    import radar.slackbot as sb
    cfg_dir = _cfg_dir(tmp_path, "slack_detail: true\nslack_bot: true\n")
    run, state, b = _briefs(tmp_path, monkeypatch, cfg_dir)
    _fill(b["1001"], "traduccion_es", "Traducción completa.")
    _fill(b["1001"], "analisis_es", "Análisis breve.")
    fake = sb.FakeTransport({})
    monkeypatch.setattr(sb, "UrllibTransport", lambda *a, **k: fake)
    monkeypatch.setattr(cli, "post", lambda m: (_ for _ in ()).throw(AssertionError("webhook used")))
    monkeypatch.setenv("SLACK_BOT_TOKEN", "test-token")
    monkeypatch.setenv("SLACK_CHANNEL_ID", "C1")
    assert runner.invoke(app, ["notify", str(run), "-c", str(cfg_dir), "--state", state]).exit_code == 0
    (m1, alert), (m2, detail) = fake.calls
    assert m1 == m2 == "chat.postMessage" and "thread_ts" not in alert
    assert detail["thread_ts"] == State(state).seen["1001"]["slack_ts"]


def test_long_text_is_split_within_slack_limits(jobs, cfg, now):
    from radar.score import score_job
    text = ("párrafo largo " * 400 + "\n") * 6
    chunks = _chunks(text)
    assert all(len(c) <= SLACK_SECTION_MAX for c in chunks) and len(chunks) > 1
    msg = build_detail(score_job(jobs["1001"], cfg, now), text * 20, "análisis", brief_url="https://x/b.md")
    assert len(msg["blocks"]) <= 50 and "recortado" in json.dumps(msg["blocks"][-1], ensure_ascii=False)
