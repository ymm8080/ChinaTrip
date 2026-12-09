# -*- coding: utf-8 -*-
"""R91：容量超出时先算完整删除集合，再一次性删除/重排。"""

from __future__ import annotations

from datetime import time

from app.services.itinerary.models import DayPlan, ItineraryPlan, VisitItem
from app.services.trip_solver.assembly.materialize import (
    _plan_capacity_removals,
    enforce_travel_gaps,
)


def _site(
    item_id: str,
    name: str,
    *,
    start: time,
    end: time,
    rank: int,
    must: bool = False,
) -> VisitItem:
    return VisitItem(
        item_id=item_id,
        name=name,
        city="北京",
        day=1,
        category="park",
        start_time=start,
        end_time=end,
        duration_minutes=(end.hour * 60 + end.minute)
        - (start.hour * 60 + start.minute),
        site_rank=rank,
        must=must,
    )


def _plan(items: list[VisitItem]) -> ItineraryPlan:
    return ItineraryPlan(
        itinerary_id="it-r91-capacity",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=list(items))],
    )


def test_capacity_removal_set_is_planned_before_real_deletion():
    a = _site("v1", "高优", start=time(9, 0), end=time(13, 0), rank=0)
    b = _site("v2", "次优", start=time(13, 0), end=time(17, 0), rank=40)
    c = _site("v3", "低优", start=time(17, 0), end=time(21, 1), rank=45)
    d = _site("v4", "最低", start=time(21, 0), end=time(22, 32), rank=50)
    day = _plan([a, b, c, d]).days[0]

    victims = _plan_capacity_removals(day, 21 * 60 + 30)

    # 预计算带完整集合：删 v4 后剩余卡顺延 1 分钟即收口，故只需删 v4；
    # 关键是集合在真实删除前一次算好，而不是边删边重排。
    assert [v.item_id for v in victims] == ["v4"]
    assert all(v in day.items for v in victims)

    plan = _plan([a, b, c, d])
    notes = enforce_travel_gaps(plan)
    names = [i.name for dd in plan.days for i in dd.items]
    assert "最低" not in names
    assert "低优" in names
    assert {u.name for u in plan.unplaced} >= {"最低"}
    assert any("容量超出" in n for n in notes)


def test_must_removed_by_capacity_is_user_visible():
    a = _site("v1", "必去甲", start=time(9, 0), end=time(13, 0), rank=0, must=True)
    b = _site("v2", "必去乙", start=time(13, 0), end=time(17, 0), rank=30, must=True)
    c = _site(
        "v3", "必去丙", start=time(17, 0), end=time(22, 30), rank=50, must=True
    )
    plan = _plan([a, b, c])

    notes = enforce_travel_gaps(plan)

    names = [i.name for dd in plan.days for i in dd.items]
    assert "必去丙" not in names
    assert "必去丙" in plan.unarranged_musts
    assert any(u.name == "必去丙" and u.reason == "capacity" for u in plan.unplaced)
    assert any("容量超出" in n and "必去丙" in n for n in notes)
