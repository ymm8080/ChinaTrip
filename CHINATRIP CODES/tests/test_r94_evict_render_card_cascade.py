# -*- coding: utf-8 -*-
"""R94：evict 全族级联清孤儿接驳卡回归测试。

R92/R93 只在地理归位/纯度移点与 fast-turn 出站接入
``pipeline.drop_orphan_render_cards``。其余会移出站点卡的收口——
楔子清障、白天入场闸、越午夜闸、21:00 日终闸、三片区补点清退，
以及 materialize.enforce_travel_gaps 的容量撤下/日终让位——此前
只删站点、不级联，挂在站点上的 access-out-/access-return-/
taxi-board- 渲染卡会空跑（R92 Day1 幽灵班车同型）。

本文件逐个 evict 出口验证：宿主站点被移出后，其渲染卡同步消失；
活宿主卡保留；重复调用幂等。
"""

from __future__ import annotations

import inspect
import sys
from datetime import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.agent.plan import (
    _evict_evening_gate_breachers,
    _evict_past_day_end_sights,
    _evict_past_midnight_sights,
    _evict_third_cluster_extras,
    _evict_wedge_strays,
)
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem
from app.services.trip_solver.assembly.materialize import enforce_travel_gaps


def _v(
    item_id: str,
    name: str,
    *,
    day: int = 1,
    start: time | None = time(9, 0),
    end: time | None = time(10, 0),
    minutes: int | None = 60,
    lon: float = 116.40,
    lat: float = 39.90,
    category: str = "attraction",
    city: str = "北京",
    **kw,
) -> VisitItem:
    if minutes is None and start is not None and end is not None:
        minutes = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    return VisitItem(
        item_id=item_id,
        name=name,
        city=city,
        day=day,
        category=category,
        duration_minutes=minutes,
        start_time=start,
        end_time=end,
        location=GeoPoint(lon=lon, lat=lat),
        **kw,
    )


def _render_cards(owner: str, *, day: int = 1) -> list[VisitItem]:
    """宿主站点名下的三张派生渲染卡。"""
    return [
        _v(
            f"access-out-{owner}",
            "🚌 去程",
            day=day,
            start=time(7, 0),
            end=time(8, 0),
            category="transfer",
        ),
        _v(
            f"access-return-{owner}",
            "🚌 回城",
            day=day,
            start=time(18, 0),
            end=time(19, 0),
            category="transfer",
        ),
        _v(
            f"taxi-board-{owner}",
            "🚕 去乘车点",
            day=day,
            start=time(6, 40),
            end=time(7, 0),
            category="transfer",
        ),
    ]


def _plan(*days: DayPlan) -> ItineraryPlan:
    return ItineraryPlan(
        itinerary_id="it-test-r94",
        cities=["北京"],
        days=list(days),
        assumptions=[],
    )


def _ids(plan: ItineraryPlan) -> set[str]:
    return {str(i.item_id or "") for d in plan.days for i in d.items}


def _assert_orphans_gone(plan: ItineraryPlan, owner: str, *, kept: set[str]) -> None:
    ids = _ids(plan)
    assert owner not in ids
    for tail in ("access-out", "access-return", "taxi-board"):
        assert f"{tail}-{owner}" not in ids
    assert kept <= ids


# ---------------------------------------------------------------- 5 处 evict


def test_evict_wedge_strays_cascades_orphan_cards():
    """楔子清障删远郊孤岛 → 其去程/回城/打车卡同步清掉。"""
    d1 = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _v("v1", "远郊孤岛", lon=116.40, lat=39.90, start=time(10, 0)),
            # 当日 >2km 的非餐演核心，令 v1 成为真孤岛楔子
            _v("v2", "异簇核心", lon=116.60, lat=40.05, start=time(14, 0)),
            *_render_cards("v1"),
        ],
    )
    d2 = DayPlan(
        day=2,
        base_city="北京",
        items=[_v("v3", "近邻伴", lon=116.405, lat=39.905, start=time(9, 0))],
    )
    plan = _plan(d1, d2)

    _evict_wedge_strays(plan)

    _assert_orphans_gone(plan, "v1", kept={"v2", "v3"})
    # 幂等：二次调用无动作
    assert _evict_wedge_strays(plan) == []
    assert _ids(plan) == {"v2", "v3"}


def test_evict_evening_gate_cascades_orphan_cards():
    """白天入场闸移出封闭景点 → 其渲染卡同步清掉。"""
    site = _v(
        "v1",
        "静安寺",
        day=1,
        start=time(19, 0),
        end=time(20, 30),
        lon=121.47,
        lat=31.23,
        city="上海",
        poi_id="jas",
        opening_hours="周一至周日 07:30-18:00",
    )
    plan = _plan(
        DayPlan(
            day=1,
            base_city="上海",
            items=[site, *_render_cards("v1")],
        )
    )
    plan.cities = ["上海"]

    notes = _evict_evening_gate_breachers(plan)

    assert notes and "静安寺" in notes[0]
    _assert_orphans_gone(plan, "v1", kept=set())
    assert _evict_evening_gate_breachers(plan) == []


def test_evict_past_midnight_cascades_orphan_cards():
    """越午夜闸移出 23:00 后假条目 → 其渲染卡同步清掉。"""
    plan = _plan(
        DayPlan(
            day=1,
            base_city="北京",
            items=[
                _v("v1", "越午夜观光", start=time(23, 30), end=time(23, 30)),
                *_render_cards("v1"),
            ],
        )
    )

    notes = _evict_past_midnight_sights(plan)

    assert notes and "越午夜" in notes[0]
    _assert_orphans_gone(plan, "v1", kept=set())
    assert _evict_past_midnight_sights(plan) == []


def test_evict_past_day_end_cascades_orphan_cards():
    """21:00 日终闸移出晚开场观光 → 其渲染卡同步清掉。"""
    plan = _plan(
        DayPlan(
            day=1,
            base_city="北京",
            items=[
                _v("v1", "晚场观光", start=time(21, 30), end=time(22, 30)),
                *_render_cards("v1"),
            ],
        )
    )

    notes = _evict_past_day_end_sights(plan)

    assert notes and "21:00" in notes[0]
    _assert_orphans_gone(plan, "v1", kept=set())
    assert _evict_past_day_end_sights(plan) == []


def test_evict_third_cluster_extras_cascades_orphan_cards():
    """三片区补点清退 → 远郊 extras- 卡及其渲染卡同步清掉。"""
    plan = _plan(
        DayPlan(
            day=1,
            base_city="北京",
            items=[
                _v("v1", "市区锚点", lon=116.40, lat=39.90, start=time(9, 0)),
                _v(
                    "extras-1",
                    "远郊补点",
                    lon=117.50,
                    lat=40.50,
                    start=time(14, 0),
                    category="attraction",
                ),
                *_render_cards("extras-1"),
            ],
        )
    )

    notes = _evict_third_cluster_extras(plan)

    assert notes and "远郊补点" in notes[0]
    _assert_orphans_gone(plan, "extras-1", kept={"v1"})
    assert _evict_third_cluster_extras(plan) == []


# ------------------------------------------ materialize.enforce_travel_gaps


def test_enforce_travel_gaps_capacity_cascades_orphan_cards():
    """容量撤下站点卡（日终超 21:30）→ 其渲染卡同步清掉。"""
    plan = _plan(
        DayPlan(
            day=1,
            base_city="北京",
            items=[
                _v("v1", "超长观光", start=time(8, 0), end=time(22, 0)),
                *_render_cards("v1"),
            ],
        )
    )

    notes = enforce_travel_gaps(plan)

    assert notes and "容量" in notes[0]
    _assert_orphans_gone(plan, "v1", kept=set())
    # 幂等：容量已收口，二次调用无动作
    assert enforce_travel_gaps(plan) == []


# ------------------------------------------------------------ 类级接线守护


def test_all_evict_exits_and_assembly_gap_call_cascade():
    """5 个 evict 函数体 + enforce_travel_gaps 出口都必须接同一原语。"""
    for fn in (
        _evict_wedge_strays,
        _evict_evening_gate_breachers,
        _evict_past_midnight_sights,
        _evict_past_day_end_sights,
        _evict_third_cluster_extras,
    ):
        src = inspect.getsource(fn)
        assert "_sweep_orphan_render_cards(plan)" in src, fn.__name__

    gap_src = inspect.getsource(enforce_travel_gaps)
    assert "drop_orphan_render_cards(plan)" in gap_src
