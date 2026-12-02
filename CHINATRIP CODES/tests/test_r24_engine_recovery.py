# -*- coding: utf-8 -*-
"""R24 tests (v2): monkeypatch entry.solve_trip (live helper lazy-imports it)."""

from types import SimpleNamespace

from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)
from app.services.trip_solver import entry, live
from app.services.trip_solver.entry import ENGINE_CPSAT, ENGINE_LEGACY


def _sight(cid):
    return VisitItem(
        item_id=cid,
        name=cid,
        category="sight",
        city="北京",
        day=1,
        duration_minutes=90,
        location=GeoPoint(lon=116.4, lat=39.9),
    )


def _plan(*items):
    return ItineraryPlan(
        itinerary_id="t",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=list(items))],
    )


def _snapshot(candidates, musts_rids, days=0):
    return SimpleNamespace(
        candidates=[SimpleNamespace(cid=c, rid=r) for c, r in candidates],
        request=SimpleNamespace(
            musts=[SimpleNamespace(rid=r) for r in musts_rids], days=days
        ),
    )


def _placed(*cids):
    return SimpleNamespace(
        solution=SimpleNamespace(items=[SimpleNamespace(cid=c) for c in cids])
    )


def test_musts_all_placed_true():
    snap = _snapshot([("c1", "r1"), ("c2", "r2")], ["r1", "r2"])
    assert live._musts_all_placed(_placed("c1", "c2"), snap) is True


def test_musts_all_placed_false_when_one_missing():
    snap = _snapshot([("c1", "r1"), ("c2", "r2")], ["r1", "r2"])
    assert live._musts_all_placed(_placed("c1"), snap) is False


def test_musts_all_placed_skips_unbound_must():
    snap = _snapshot([("c1", "r1")], ["r1", "r-nocandidate"])
    assert live._musts_all_placed(_placed("c1"), snap) is True


def test_musts_all_placed_requires_one_resolved_must():
    snap = _snapshot([("c1", None)], [])
    assert live._musts_all_placed(_placed("c1"), snap) is False


def test_recover_retries_planless_cpsat_with_doubled_budget(monkeypatch):
    calls = []

    def fake_solve(snapshot, flag=None, budget_s=0, hint=None):
        calls.append(budget_s)
        if len(calls) == 1:
            return SimpleNamespace(engine=ENGINE_CPSAT, plan=None, solution=None)
        return SimpleNamespace(
            engine=ENGINE_CPSAT, plan=_plan(_sight("c1")), solution=None
        )

    monkeypatch.setattr(entry, "solve_trip", fake_solve)
    first = fake_solve(None, budget_s=20.0)
    out = live._recover_outcome(None, first, budget_s=20.0)
    assert calls == [20.0, 40.0]
    assert out.plan is not None


def test_recover_no_retry_when_plan_exists(monkeypatch):
    calls = []

    def fake_solve(snapshot, flag=None, budget_s=0, hint=None):
        calls.append(budget_s)
        return SimpleNamespace(
            engine=ENGINE_CPSAT, plan=_plan(_sight("c1")), solution=None
        )

    monkeypatch.setattr(entry, "solve_trip", fake_solve)
    first = fake_solve(None, budget_s=20.0)
    out = live._recover_outcome(None, first, budget_s=20.0)
    assert calls == [20.0]
    assert out is first


def test_recover_retries_legacy_fallback_outcome(monkeypatch):
    # 引擎侧异常/not-ready 回落（engine=LEGACY）也先翻盘一次：瞬态基础设施错
    # 重解常可恢复（R25）。
    calls = []

    def fake_solve(snapshot, flag=None, budget_s=0, hint=None):
        calls.append(budget_s)
        if len(calls) == 1:
            return SimpleNamespace(engine=ENGINE_LEGACY, plan=None, solution=None)
        return SimpleNamespace(
            engine=ENGINE_CPSAT, plan=_plan(_sight("c1")), solution=None
        )

    monkeypatch.setattr(entry, "solve_trip", fake_solve)
    first = fake_solve(None, budget_s=20.0)
    out = live._recover_outcome(None, first, budget_s=20.0)
    assert calls == [20.0, 40.0]
    assert out.engine == ENGINE_CPSAT


def test_recover_retries_shrunk_plan(monkeypatch):
    # 请求 4 天只回 1 天=缩天盘，先重试；重试回 4 天健康盘则采用。
    calls = []

    def fake_solve(snapshot, flag=None, budget_s=0, hint=None):
        calls.append(budget_s)
        if len(calls) == 1:
            return SimpleNamespace(
                engine=ENGINE_CPSAT, plan=_plan(_sight("c1")), solution=None
            )
        return SimpleNamespace(
            engine=ENGINE_CPSAT,
            plan=ItineraryPlan(
                itinerary_id="t",
                cities=["北京"],
                days=[
                    DayPlan(day=d, base_city="北京", items=[_sight("c%d" % d)])
                    for d in (1, 2, 3, 4)
                ],
            ),
            solution=None,
        )

    monkeypatch.setattr(entry, "solve_trip", fake_solve)
    snap = _snapshot([("c1", "r1")], ["r1"], days=4)
    first = fake_solve(snap, budget_s=20.0)
    out = live._recover_outcome(snap, first, budget_s=20.0)
    assert calls == [20.0, 40.0]
    assert len(out.plan.days) == 4


def test_recover_keeps_shrunk_plan_when_retry_worse(monkeypatch):
    def fake_solve(snapshot, flag=None, budget_s=0, hint=None):
        return SimpleNamespace(engine=ENGINE_CPSAT, plan=None, solution=None)

    monkeypatch.setattr(entry, "solve_trip", fake_solve)
    snap = _snapshot([("c1", "r1")], ["r1"], days=4)
    first = SimpleNamespace(
        engine=ENGINE_CPSAT, plan=_plan(_sight("c1")), solution=None
    )
    out = live._recover_outcome(snap, first, budget_s=20.0)
    assert out is first


def test_engine_declines_shrunk_plan():
    snap = _snapshot([("c1", "r1")], ["r1"], days=4)
    out = SimpleNamespace(engine=ENGINE_CPSAT, plan=_plan(_sight("c1")))
    out.solution = _placed("c1").solution
    assert live._engine_declines(out, snap) is True


def test_engine_declines_on_legacy_or_missing_plan():
    snap = _snapshot([("c1", "r1")], ["r1"])
    assert (
        live._engine_declines(SimpleNamespace(engine=ENGINE_LEGACY, plan=None), snap)
        is True
    )
    assert (
        live._engine_declines(SimpleNamespace(engine=ENGINE_CPSAT, plan=None), snap)
        is True
    )


def test_engine_declines_degenerate_but_musts_complete_passes():
    # 空日盘（degenerate）但必去全在场 → 放行（返回 False=不回落）。
    snap = _snapshot([("c1", "r1")], ["r1"])
    degenerate = _plan()  # 无 items 的日 → degenerate
    out = SimpleNamespace(engine=ENGINE_CPSAT, plan=degenerate)
    out.solution = _placed("c1").solution
    assert live._engine_declines(out, snap) is False


def test_engine_declines_degenerate_with_missing_must():
    snap = _snapshot([("c1", "r1")], ["r1"])
    degenerate = _plan()
    out = SimpleNamespace(engine=ENGINE_CPSAT, plan=degenerate)
    out.solution = _placed().solution
    assert live._engine_declines(out, snap) is True


def test_engine_serves_healthy_plan():
    snap = _snapshot([("c1", "r1")], ["r1"])
    out = SimpleNamespace(engine=ENGINE_CPSAT, plan=_plan(_sight("c1")))
    out.solution = _placed("c1").solution
    assert live._engine_declines(out, snap) is False


def test_engine_declines_degenerate_logs_reason(caplog):
    # R79：回落必须留痕——decline 时带谓词与实测值打点（c04b81f7 案）。
    import logging as _logging

    snap = _snapshot([("c1", None)], [])
    out = SimpleNamespace(engine=ENGINE_CPSAT, plan=_plan())
    with caplog.at_level(_logging.WARNING, logger="app.services.trip_solver.live"):
        assert live._engine_declines(out, snap) is True
    assert any("engine declines" in r.getMessage() for r in caplog.records)


def test_engine_serves_healthy_plan_no_decline_warning(caplog):
    # 健康盘照常放行，不得打 decline 留痕（告警只归属真回落）。
    import logging as _logging

    snap = _snapshot([("c1", "r1")], ["r1"], days=1)
    out = SimpleNamespace(engine=ENGINE_CPSAT, plan=_plan(_sight("c1")))
    with caplog.at_level(_logging.WARNING, logger="app.services.trip_solver.live"):
        assert live._engine_declines(out, snap) is False
    assert not any("engine declines" in r.getMessage() for r in caplog.records)


def test_decline_reason_degenerate_no_musts():
    # R79：归因串与 _engine_declines 同源——退化盘+无必去=可读归因。
    snap = _snapshot([("c1", None)], [])
    out = SimpleNamespace(engine=ENGINE_CPSAT, plan=_plan())
    reason = live._decline_reason(out, snap)
    assert reason is not None
    assert "degenerate=True" in reason
    assert "musts_all_placed=False" in reason


def test_decline_reason_none_when_healthy():
    snap = _snapshot([("c1", "r1")], ["r1"], days=1)
    out = SimpleNamespace(engine=ENGINE_CPSAT, plan=_plan(_sight("c1")))
    assert live._decline_reason(out, snap) is None


def test_fallback_telemetry_record_and_emit(caplog, monkeypatch):
    # R79：回落事件自含归因——tag 独立于 solve，reason 进记录。
    import logging as _logging

    from app.services.trip_solver import snapshot as _snap_mod
    from app.services.trip_solver import telemetry as _tel

    monkeypatch.setattr(_snap_mod, "snapshot_hash", lambda s: "test-hash")
    snap = SimpleNamespace(schema_version=2)
    record = _tel.fallback_telemetry(snap, reason="degenerate=True")
    assert record["status"] == "FALLBACK"
    assert record["fallback_reason"] == "degenerate=True"
    assert record["snapshot_hash"] == "test-hash"
    with caplog.at_level(_logging.INFO, logger="app.services.trip_solver.telemetry"):
        _tel.emit(record, tag="trip_solver.fallback")
    msgs = [r.getMessage() for r in caplog.records]
    assert any(
        m.startswith("trip_solver.fallback ")
        and '"fallback_reason": "degenerate=True"' in m
        for m in msgs
    )

def test_fallback_telemetry_survives_odd_snapshot():
    # R79b：异形快照（无 hash 所需字段）不得崩回落路径——hash 记 None。
    from app.services.trip_solver import telemetry as _tel

    record = _tel.fallback_telemetry(
        SimpleNamespace(), reason="plan is None"
    )
    assert record["status"] == "FALLBACK"
    assert record["snapshot_hash"] is None
    assert record["schema_version"] is None
