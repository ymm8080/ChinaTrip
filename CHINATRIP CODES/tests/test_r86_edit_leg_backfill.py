# -*- coding: utf-8 -*-
"""R86: 引擎编辑重解缝（edit_session_via_trip_solver）结构腿班次回填。

用户实报（2026-12-03）：「城市间的交通腿曾经开发过，但最新的测试里依然
没有出现」——开局缝（start）回填的班次号在「景点清单确认有改动 → 引擎
编辑重解」后整批丢失：四条引擎缝（start/restart/replan/edit）里只有
edit 缝没有 fill_structural_leg_numbers，重解出的 xfer-* 结构腿只剩
占位时刻、无班次号/车站，会话 assumptions 里还留着开局缝的旧「自动选定」
行（卡面与披露各说各话）。本缝补齐同口径回填。
"""

from __future__ import annotations

import asyncio
from datetime import time as dtime

from app.services.agent.plan import PlanningAgent, PlanSession
from app.services.itinerary import (
    DayPlan,
    DiffOp,
    GeoPoint,
    ItineraryPlan,
    TransferItem,
    VisitItem,
)
from tests.test_plan_api import StubAdapter


def _sight(item_id: str, name: str, day: int, city: str) -> VisitItem:
    return VisitItem(
        item_id=item_id,
        name=name,
        category="sight",
        city=city,
        day=day,
        start_time=dtime(9, 0),
        end_time=dtime(12, 0),
        duration_minutes=180,
        location=GeoPoint(lon=116.40, lat=39.90),
    )


def _session_with_plan() -> PlanSession:
    plan = ItineraryPlan(
        itinerary_id="it-r86",
        cities=["北京", "上海"],
        start_date="2026-12-07",
        days=[
            DayPlan(day=1, base_city="北京", items=[_sight("v1", "故宫", 1, "北京")]),
            DayPlan(day=2, base_city="上海", items=[_sight("v2", "外滩", 2, "上海")]),
        ],
    )
    return PlanSession(
        session_id="s-r86",
        device_id="d-r86",
        state="ready",
        plan=plan,
        start_date="2026-12-07",
    )


def _edited_plan(with_user_number: bool = False) -> ItineraryPlan:
    """引擎编辑重解的产物：全新 xfer 结构腿（占位时刻、无班次号）。"""
    xfer = TransferItem(
        item_id="xfer-d2",
        day=2,
        seq=0,
        from_city="北京",
        to_city="上海",
        mode="train",
        start_time=dtime(8, 30),
        end_time=dtime(10, 30),
        duration_minutes=120,
        train_no="G99" if with_user_number else None,
    )
    return ItineraryPlan(
        itinerary_id="it-r86",
        cities=["北京", "上海"],
        start_date="2026-12-07",
        days=[
            DayPlan(day=1, base_city="北京", items=[_sight("v2", "外滩", 1, "上海")]),
            DayPlan(
                day=2,
                base_city="上海",
                items=[xfer, _sight("v1", "故宫", 2, "北京")],
            ),
        ],
    )


def _run_edit(monkeypatch, edited_plan, stale_notes=()):
    from app.services.trip_solver import live as _live

    monkeypatch.setattr(
        _live, "edit_session_via_trip_solver", lambda *a, **k: (edited_plan, None)
    )
    agent = PlanningAgent(StubAdapter([]))
    session = _session_with_plan()
    session.assumptions.extend(stale_notes)
    diffs = [DiffOp(op="move", item_id="v1", new_day=2)]
    plan, _change, _notes = asyncio.run(
        agent._apply_with_repair(session, diffs, "把故宫挪到第二天")
    )
    return plan, session


def test_edit_seam_backfills_structural_leg_numbers(monkeypatch):
    """编辑缝重解出的无号结构腿必须回填真实班次（与 start/replan 缝同口径）。"""
    plan, session = _run_edit(monkeypatch, _edited_plan())
    xfer = next(it for d in plan.days for it in d.items if isinstance(it, TransferItem))
    # 腿窗 (08:00,12:00) 内最早班 = G3 09:00（R84b 窗口语义）
    assert xfer.train_no == "G3"
    assert (xfer.start_time, xfer.end_time) == (dtime(9, 0), dtime(13, 36))
    assert any("自动选定" in a and "G3" in a for a in session.assumptions)


def test_edit_seam_respects_user_filled_number(monkeypatch):
    """用户已填班次（铁律19 用户权威）绝不被回填覆盖。"""
    plan, session = _run_edit(monkeypatch, _edited_plan(with_user_number=True))
    xfer = next(it for d in plan.days for it in d.items if isinstance(it, TransferItem))
    assert xfer.train_no == "G99"
    assert (xfer.start_time, xfer.end_time) == (dtime(8, 30), dtime(10, 30))
    assert not any("自动选定" in a for a in session.assumptions)


def test_edit_seam_backfill_failure_still_delivers(monkeypatch):
    """回填异常不拦交付：保留占位卡，行程照常返回。"""
    from app.services.trip_solver import leg_numbers as _ln

    async def _boom(*a, **k):
        raise RuntimeError("timetable down")

    monkeypatch.setattr(_ln, "fill_structural_leg_numbers", _boom)
    plan, _session = _run_edit(monkeypatch, _edited_plan())
    xfer = next(it for d in plan.days for it in d.items if isinstance(it, TransferItem))
    assert xfer.train_no is None
    assert (xfer.start_time, xfer.end_time) == (dtime(8, 30), dtime(10, 30))


def test_edit_seam_drops_superseded_auto_disclosure(monkeypatch):
    """编辑重解换班后，旧「自动选定」行必须撤掉（R86c：卡面与披露同口径）。"""
    stale = ("第2天 北京→上海 自动选定train G2445（按当日时刻表）",)
    _plan, session = _run_edit(monkeypatch, _edited_plan(), stale_notes=stale)
    auto = [a for a in session.assumptions if "自动选定" in a]
    assert len(auto) == 1
    assert "G3" in auto[0]
    assert not any("G2445" in a for a in session.assumptions)


def test_edit_seam_source_gate():
    """源码门：编辑缝必须挂回填（防回归成四条缝口径不一）。"""
    import inspect

    from app.services.agent.plan import PlanningAgent as _PA

    src = inspect.getsource(_PA._apply_with_repair)
    assert "fill_structural_leg_numbers" in src
