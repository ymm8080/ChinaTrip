# -*- coding: utf-8 -*-
"""R80（2026-12-02）：夜游/游船 evening 硬晚窗在 legacy 道同源对齐（R60c 残留）。

R60b 信号核（名/营业夜航证据；bvt=any 为主流形态）把珠江夜游等收进夜游家族，
引擎 enrich 已钉 17:00-21:00 硬晚窗；legacy 道旧口径只认显式 bvt 档位——兜底
排序（「求解器未收敛，时间已按顺序兜底排列」路径）把广州珠江夜游排 15:35 早场
（R60c 实录）。本文件钉住：①_best_visit_window 单源真值（显式档位/信号件回落/
纯日间船不收）；②兜底排序把信号件落 17:00 后；③_probe_visit_slot 同口径；
④solver._visit_spec 夜游 lo>=17:00；⑤源码门：三处消费同源 + solver 回落分支在位。
"""

from __future__ import annotations

import io
from datetime import time
from pathlib import Path

from app.services.agent.plan import (
    _best_visit_window,
    _fallback_sequence_times,
    _probe_visit_slot,
)
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)
from app.services.itinerary.solver import _BEST_VISIT_WINDOWS, _visit_spec

_CITY = "广州"


def _visit(
    item_id: str,
    name: str,
    *,
    bvt: str = "any",
    hours: str | None = None,
    dur: int = 90,
) -> VisitItem:
    return VisitItem(
        item_id=item_id,
        name=name,
        city=_CITY,
        day=1,
        category="attraction",
        duration_minutes=dur,
        best_visit_time=bvt,
        opening_hours=hours,
        location=GeoPoint(lon=113.26, lat=23.11),
    )


def test_best_visit_window_single_source_truth_table():
    # R60b 信号件（bvt=any、营业含夜航段）→ evening 硬晚窗
    cruise_any = _visit("v1", "珠江夜游（天字码头）", bvt="any", hours="18:00-21:00")
    assert _best_visit_window(cruise_any) == _BEST_VISIT_WINDOWS["evening"]
    # 显式 evening 标的照旧
    explicit = _visit("v2", "某夜景", bvt="evening")
    assert _best_visit_window(explicit) == _BEST_VISIT_WINDOWS["evening"]
    # 普通景点（无时段标）→ 无窗，不受影响
    plain = _visit("v3", "越秀公园", bvt="any", hours="09:00-17:00")
    assert _best_visit_window(plain) is None
    # 纯日间船（无夜航证据，玄武湖 17:30 闭园形态）→ 信号核不收，仍无窗
    day_boat = _visit("v4", "玄武湖游船", bvt="any", hours="08:00-17:30")
    assert _best_visit_window(day_boat) is None


def test_fallback_sequence_pins_signal_cruise_after_1700():
    plan = ItineraryPlan(
        itinerary_id="t-r80",
        cities=[_CITY],
        days=[
            DayPlan(
                day=1,
                base_city=_CITY,
                items=[
                    _visit("a1", "陈家祠", hours="09:00-17:00"),
                    _visit(
                        "a2",
                        "珠江夜游（天字码头）",
                        bvt="any",
                        hours="18:00-21:00",
                        dur=120,
                    ),
                    _visit("a3", "沙面", hours="09:00-17:00"),
                ],
            )
        ],
    )
    _fallback_sequence_times(plan)
    cruise = next(i for i in plan.days[0].items if i.item_id == "a2")
    assert cruise.start_time is not None, "兜底排序必须给出时刻"
    assert cruise.start_time >= time(17, 0), "夜游/游船信号件不得落 17:00 前早场"


def test_probe_visit_slot_evening_floor():
    cruise = _visit("v9", "珠江夜游", bvt="any", hours="18:00-21:00", dur=120)
    assert _probe_visit_slot(cruise, [], [], {}, 21 * 60 + 30) == 17 * 60


def test_visit_spec_night_cruise_evening_window():
    cruise = _visit("s1", "珠江夜游", bvt="any", hours="18:00-21:00", dur=120)
    spec = _visit_spec(cruise, {})
    assert spec is not None
    assert spec.lo >= 17 * 60, "legacy CP 规格窗：夜游/游船 lo 不得早于 17:00"
    day_boat = _visit("s2", "玄武湖游船", bvt="any", hours="08:00-17:30")
    spec2 = _visit_spec(day_boat, {})
    assert spec2 is not None
    assert spec2.lo < 17 * 60, "纯日间船不吃晚窗（信号核挡在门外）"


def test_source_gate_shared_window_consumers():
    """源码门：三处落位消费同源 _best_visit_window + solver 回落分支在位。"""
    root = Path(__file__).resolve().parents[1]
    plan_src = (
        io.open(root / "app" / "services" / "agent" / "plan.py", "rb")
        .read()
        .decode("utf-8")
    )
    assert plan_src.count("def _best_visit_window(") == 1
    # def 行 + rivet/④/probe 三处调用 + geo 模拟器（2026-12-13 Day8
    # 软锚整段重排落时模拟同源消费）= 5
    assert plan_src.count("_best_visit_window(") == 5
    assert "    is_night_cruise_item," in plan_src
    solver_src = (
        io.open(root / "app" / "services" / "itinerary" / "solver.py", "rb")
        .read()
        .decode("utf-8")
    )
    assert solver_src.count("best is None and is_night_cruise_item(item)") == 1
