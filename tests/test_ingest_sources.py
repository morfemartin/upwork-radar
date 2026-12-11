import json
import shutil

from typer.testing import CliRunner

from radar.cli import app
from radar.ingest import duplicates, ingest_dir, ingest_sources

from .conftest import ROOT

runner = CliRunner()


def _run(tmp_path):
    run = tmp_path / "20261115T190000Z"
    shutil.copytree(ROOT / "tests" / "fixtures" / "raw", run / "raw")
    return run


def test_sources_track_search_and_run(tmp_path):
    run = _run(tmp_path)
    src = ingest_sources(run / "raw")
    assert set(src) == {j.id for j in ingest_dir(run / "raw")}
    s = src["1001"][0]
    assert s.search_id == "01_search" and s.run == "20261115T190000Z"
    assert duplicates(src) == {}


def test_cross_search_duplicates_and_echoed_params(tmp_path):
    run = _run(tmp_path)
    data = json.loads((run / "raw" / "01_search.json").read_text())
    data["params"] = {"query": "saas launch video", "sort": "recency"}
    (run / "raw" / "05_motion_recency.json").write_text(json.dumps(data))
    src = ingest_sources(run / "raw")
    assert duplicates(src)["1001"] == ["01_search", "05_motion_recency"]
    echoed = [s for s in src["1001"] if s.search_id == "05_motion_recency"][0]
    assert echoed.query == "saas launch video" and echoed.sort == "recency"
    # ingest output itself is unchanged by the extra file (same jobs, deduped)
    assert len(ingest_dir(run / "raw")) == len(ingest_dir(ROOT / "tests" / "fixtures" / "raw"))


def test_sources_command_writes_file(tmp_path):
    run = _run(tmp_path)
    r = runner.invoke(app, ["sources", str(run)])
    assert r.exit_code == 0, r.stdout
    data = json.loads((run / "sources.json").read_text())
    assert data["1001"][0]["search_id"] == "01_search"
