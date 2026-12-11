from datetime import date, timedelta

import pytest
from typer.testing import CliRunner

from radar import learning
from radar.cli import app
from radar.learning import Learning, Sample

runner = CliRunner()
CREATED = date(2026, 9, 1)
AS_OF = date(2026, 12, 11)


def _samples(n=40, pa=0.1, pb=0.4, start=date(2026, 9, 2)):
    out = []
    for i in range(n):
        day = start + timedelta(days=i)
        out.append(Sample(variant="a", submitted=day, observed=day + timedelta(days=7), success=(i % 10) < pa * 10))
        out.append(Sample(variant="b", submitted=day, observed=day + timedelta(days=7), success=(i % 10) < pb * 10))
    return out


def _hyp(**kw):
    base = dict(id="h1", title="Precio en fases para motion", statement="Proponer fases sube entrevistas",
                created=CREATED, samples=_samples(), scope="rafnel", lane="motion_ui")
    base.update(kw)
    return learning.new_hypothesis(**base)


def test_ai_output_always_starts_as_hypothesis():
    with pytest.raises(ValueError):
        Learning(id="x", title="t", statement="s", level="fact", origin="ai", created=CREATED)
    assert _hyp().level == "hypothesis" and _hyp().origin == "ai"
    Learning(id="f", title="t", statement="s", level="fact", origin="data", created=CREATED)


def test_newcombe_interval():
    d, lo, hi = learning.newcombe_diff(4, 40, 16, 40)
    assert d == pytest.approx(0.3) and lo > 0 and hi < 0.5
    d, lo, hi = learning.newcombe_diff(5, 40, 6, 40)
    assert lo < 0 < hi


def test_all_gates_pass_only_with_approval():
    h = _hyp()
    gates = {g.gate: g.ok for g in learning.check(h, AS_OF)}
    assert gates == {"leakage": True, "maturity": True, "sample": True, "interval": True, "windows": True,
                     "approval": False}
    with pytest.raises(ValueError, match="approval"):
        learning.promote(h, AS_OF)
    h = h.model_copy(update={"approved_by": "rafnel", "approved_at": AS_OF})
    v = learning.promote(h, AS_OF)
    assert v.level == "validated"


def test_small_or_immature_samples_fail():
    h = _hyp(samples=_samples(n=20), approved_by="rafnel", approved_at=AS_OF)
    assert {g.gate for g in learning.check(h, AS_OF) if not g.ok} == {"sample"}
    fresh = _hyp(samples=_samples(start=AS_OF - timedelta(days=40)), approved_by="r", approved_at=AS_OF)
    failing = {g.gate for g in learning.check(fresh, AS_OF) if not g.ok}
    assert "sample" in failing                      # the last 14 days do not count yet


def test_future_leakage_and_retrospective_evidence_fail():
    leaky = _hyp(created=date(2026, 10, 1))         # half the evidence predates the hypothesis
    assert not {g.gate: g.ok for g in learning.check(leaky, AS_OF)}["leakage"]
    late = _hyp(samples=_samples() + [Sample(variant="a", submitted=date(2026, 9, 3),
                                             observed=AS_OF + timedelta(days=1))])
    assert not {g.gate: g.ok for g in learning.check(late, AS_OF)}["leakage"]


def test_windows_must_agree():
    # B wins clearly in the first window, loses in the second: overall still positive, windows disagree
    first = _samples(n=40, pa=0.0, pb=0.9)
    second = _samples(n=40, pa=0.4, pb=0.2, start=date(2026, 10, 15))
    h = _hyp(samples=first + second)
    gates = {g.gate: g.ok for g in learning.check(h, AS_OF)}
    assert gates["interval"] and not gates["windows"]


def test_rule_needs_a_pr_and_is_never_automatic():
    with pytest.raises(ValueError):
        Learning(id="r", title="t", statement="s", level="rule", origin="human", created=CREATED)
    with pytest.raises(ValueError):
        learning.promote(Learning(id="v", title="t", statement="s", level="validated", origin="ai",
                                  created=CREATED, samples=_samples(), approved_by="r", approved_at=AS_OF), AS_OF)


def test_storage_and_cli(tmp_path):
    learning.save(_hyp(), tmp_path)
    learning.save(Learning(id="f1", title="t", statement="s", level="fact", origin="data", created=CREATED), tmp_path)
    assert learning.load(tmp_path / "h1.yaml").samples[0].variant == "a"
    r = runner.invoke(app, ["learn", "status", "--dir", str(tmp_path)])
    assert r.exit_code == 0 and "hypothesis: 1" in r.stdout and "fact: 1" in r.stdout
    r = runner.invoke(app, ["learn", "check", "h1", "--dir", str(tmp_path), "--as-of", AS_OF.isoformat()])
    assert r.exit_code == 1 and "NO  approval" in r.stdout and "OK  interval" in r.stdout
