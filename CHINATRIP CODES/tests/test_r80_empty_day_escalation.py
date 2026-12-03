# -*- coding: utf-8 -*-
"""R80：空白日升级重解（退化盘回落 legacy 前最后的引擎翻盘）的契约测试。

钉住四件事：
1. ``_empty_plan_days`` 报整天空白日；
2. 天数超过上限 / 盘已健康 / 升级解不更好 → 不采纳（回落语义不变）；
3. 升级解更好 → 引擎承接 + Q3 披露随盘；
4. 缝里真的接上：退化盘触发、健康盘不触发。
"""

from __future__ import annotations

from datetime import time
from types import SimpleNamespace

from app.services.itinerary.models import VisitItem
from app.services.trip_solver import live


def _vit(day):
    return VisitItem(
        item_id="x%d" % id(day),
        name="景点",
        city="上海",
        day=day,
        category="attraction",
        start_time=time(9, 0),
        end_time=time(10, 0),
    )


def _plan(*day_item_counts):
    return SimpleNamespace(
        days=[
            SimpleNamespace(day=i + 1, items=[_vit(i + 1) for _ in range(n)])
            for i, n in enumerate(day_item_counts)
        ],
        assumptions=[],
    )


def _snapshot(days):
    return SimpleNamespace(
        request=SimpleNamespace(days=days, lang="zh", cities=("上海",)),
        candidates=(),
        weather=(),
        schema_version=2,
    )


class _Outcome:
    def __init__(self, plan, requested="cpsat"):
        self.plan = plan
        self.solution = SimpleNamespace(status="FEASIBLE")
        self.requested = requested
        self.engine = "cpsat"
        self.fallback = False
        self.disclosures = []


def _stub_engine_inputs(monkeypatch):
    monkeypatch.setattr(
        "app.services.trip_solver.entry._flag_times_for", lambda snap: {}
    )
    monkeypatch.setattr(
        "app.services.trip_solver.inputs.enrich.enrich",
        lambda snap, flag_times=None: object(),
    )


def test_empty_plan_days_reports_blank_days():
    assert live._empty_plan_days(_plan(0, 3, 0, 5)) == [1, 3]
    assert live._empty_plan_days(_plan(2, 1)) == []
    assert live._empty_plan_days(None) == []


def test_escalation_uses_chunks_beyond_single_solve_cap(monkeypatch):
    # R83：>5 天不再直接放弃，进入路线日窗分块；分块失败才维持回落。
    calls = []

    def reject(snapshot, outcome, budget_s):
        calls.append((snapshot.request.days, budget_s))
        return None

    monkeypatch.setattr(
        "app.services.trip_solver.chunked.try_chunked_escalation", reject
    )
    assert (
        live._escalate_degenerate(_snapshot(6), _Outcome(_plan(0, 2, 0)), 3.0) is None
    )
    assert calls == [(6, 3.0)]


def test_escalation_skipped_when_plan_healthy():
    assert (
        live._escalate_degenerate(_snapshot(5), _Outcome(_plan(2, 3, 1)), 3.0) is None
    )


def test_escalation_rejected_when_not_better(monkeypatch):
    _stub_engine_inputs(monkeypatch)
    calls = []

    def fake_solve(enriched, budget_s=0.0, **kw):
        calls.append((budget_s, kw.get("tier_det"), kw.get("tier2_det")))
        return SimpleNamespace(status="FEASIBLE")

    monkeypatch.setattr(
        "app.services.trip_solver.model.solve.solve_snapshot", fake_solve
    )
    monkeypatch.setattr(
        "app.services.trip_solver.assembly.assemble",
        lambda solution, snapshot, lang="zh": _plan(0, 0, 2, 0, 0),
    )
    assert (
        live._escalate_degenerate(_snapshot(5), _Outcome(_plan(0, 2, 0, 0, 0)), 3.0)
        is None
    )
    assert calls and calls[0][2] == live.LIVE_ESCALATION_TIER2_DET
    # 雨天卡点在 weather_days 层（1.2 地板）：升级必须同时抬基础层
    assert calls[0][1] == live.LIVE_ESCALATION_TIER_DET
    assert calls[0][0] >= live.LIVE_ESCALATION_BUDGET_S


def test_escalation_serves_and_discloses_when_better(monkeypatch):
    _stub_engine_inputs(monkeypatch)
    monkeypatch.setattr(
        "app.services.trip_solver.model.solve.solve_snapshot",
        lambda enriched, budget_s=0.0, **kw: SimpleNamespace(status="FEASIBLE"),
    )
    monkeypatch.setattr(
        "app.services.trip_solver.assembly.assemble",
        lambda solution, snapshot, lang="zh": _plan(2, 3, 1, 2, 1),
    )
    out = live._escalate_degenerate(_snapshot(5), _Outcome(_plan(0, 2, 0, 0, 0)), 3.0)
    assert out is not None and out.engine == "cpsat"
    assert live._empty_plan_days(out.plan) == []
    assert any("升级重解" in str(a) for a in out.plan.assumptions)


def _stub_seam(monkeypatch, first_plan, escalated):
    """把开局缝的非引擎步骤打成桩：快照/校验/首解/恢复/退化判定/回落判定/升级。"""
    from app.services.trip_solver import entry

    # conftest 全量把 TRIP_SOLVER 钉成 legacy（要引擎的用例自己 setenv）
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    monkeypatch.setattr(entry, "engine_flag", lambda env=None: "cpsat")
    monkeypatch.setattr(entry, "serving_ready", lambda: (True, ""))
    monkeypatch.setattr(live, "snapshot_from_request", lambda **kw: _snapshot(5))
    monkeypatch.setattr(
        "app.services.trip_solver.types.validate_snapshot", lambda snap: []
    )
    monkeypatch.setattr(entry, "solve_trip", lambda snap, **kw: _Outcome(first_plan))
    monkeypatch.setattr(live, "_recover_outcome", lambda snap, out, budget: out)
    monkeypatch.setattr(
        live,
        "_degenerate_plan",
        lambda plan: plan is None or bool(live._empty_plan_days(plan)),
    )
    monkeypatch.setattr(
        live,
        "_engine_declines",
        lambda out, snap: bool(live._empty_plan_days(getattr(out, "plan", None))),
    )
    monkeypatch.setattr(
        live, "_escalate_degenerate", lambda snap, out, budget: escalated
    )
    monkeypatch.setattr(live, "_fill_detail_from_store", lambda plan, store: 0)
    # 回落遥测（R79b 接入）需要完整快照字段：测试桩把 emitters 打成恒真
    monkeypatch.setattr(
        "app.services.trip_solver.telemetry.fallback_telemetry",
        lambda snap, reason="": {"reason": reason},
    )
    monkeypatch.setattr(
        "app.services.trip_solver.telemetry.emit", lambda rec, tag=None: rec
    )


def test_seam_escalates_degenerate_plan(monkeypatch):
    _stub_seam(monkeypatch, _plan(0, 2, 0, 0, 0), _Outcome(_plan(2, 3, 1, 1, 2)))
    session, outcome = live.generate_session_via_trip_solver(
        device_id="t",
        cities=["上海"],
        days=5,
        start_date="2026-12-07",
        musts=[],
        store=None,
    )
    assert session is not None, "升级解更好时引擎必须承接（不再回落 legacy）"
    assert live._empty_plan_days(session.plan) == []


def test_seam_keeps_declining_when_escalation_rejected(monkeypatch):
    _stub_seam(monkeypatch, _plan(0, 2, 0, 0, 0), None)
    session, outcome = live.generate_session_via_trip_solver(
        device_id="t",
        cities=["上海"],
        days=5,
        start_date="2026-12-07",
        musts=[],
        store=None,
    )
    assert session is None
    assert outcome.fallback is True


def test_seam_does_not_escalate_healthy_plan(monkeypatch):
    seen = {}

    def spy(snap, out, budget):
        seen["called"] = True
        return None

    _stub_seam(monkeypatch, _plan(2, 3, 1, 2, 1), None)
    monkeypatch.setattr(live, "_escalate_degenerate", spy)
    session, outcome = live.generate_session_via_trip_solver(
        device_id="t",
        cities=["上海"],
        days=5,
        start_date="2026-12-07",
        musts=[],
        store=None,
    )
    assert session is not None and not seen.get("called")
