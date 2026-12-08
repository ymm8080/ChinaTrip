# -*- coding: utf-8 -*-
"""2026-12-07 上海 D8/D9 四条 iron-rule error 的回归门。

禁止再把「两件整日必去同日」或「餐卡 0/15 分钟贴排」交付给用户：
生成端补闸 + 出站端收口各测一遍，出站收口必须幂等。
"""

from datetime import time

from app.services.agent.plan import _drop_same_day_full_days
from app.services.itinerary.closeout import close_out_response
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)
from app.services.itinerary.rules import validate_plan

_CRUISE = GeoPoint(lon=121.50795879419016, lat=31.24425872923587)
_FLAIR = GeoPoint(lon=121.50556375779908, lat=31.23456156579647)
_BUND = GeoPoint(lon=121.4903, lat=31.2398)


def _visit(
    item_id: str,
    name: str,
    start: time,
    end: time,
    *,
    category: str = "attraction",
    duration: int | None = None,
    location: GeoPoint | None = None,
    soft_pin: bool = False,
) -> VisitItem:
    return VisitItem(
        item_id=item_id,
        name=name,
        city="上海",
        day=9,
        category=category,
        duration_minutes=duration
        if duration is not None
        else end.hour * 60 + end.minute - start.hour * 60 - start.minute,
        start_time=start,
        end_time=end,
        location=location,
        soft_pin=soft_pin,
    )


def _plan(*items: VisitItem, day: int = 9) -> ItineraryPlan:
    return ItineraryPlan(
        itinerary_id="it-closeout",
        cities=["上海"],
        days=[DayPlan(day=day, base_city="上海", items=list(items))],
        start_date="2026-12-14",
    )


def _errors(plan: ItineraryPlan) -> list[tuple[int, str]]:
    return [
        (v.rule_id, v.message)
        for v in validate_plan(plan, poi_hours=[]).violations
        if v.severity.value == "error"
    ]


def test_must_merge_full_day_collision_dropped_at_source():
    picked = [
        {
            "day": 8,
            "name": "上海迪士尼乐园",
            "category": "theme_park",
            "duration_minutes": 480,
            "city": "上海",
        },
        {
            "day": 8,
            "name": "上海科技馆",
            "category": "museum",
            "duration_minutes": 480,
            "city": "上海",
        },
        {
            "day": 8,
            "name": "晚饭（自由安排）",
            "category": "food",
            "duration_minutes": 90,
            "city": "上海",
        },
    ]
    notes: list = []
    kept = _drop_same_day_full_days(picked, notes)
    assert [x["name"] for x in kept] == ["上海迪士尼乐园", "晚饭（自由安排）"]
    assert "上海科技馆" in str(notes[0])


def test_response_drops_second_full_day_and_discloses():
    plan = _plan(
        _visit(
            "v18",
            "上海迪士尼乐园",
            time(8, 30),
            time(16, 30),
            category="theme_park",
            duration=480,
        ),
        _visit(
            "v17",
            "上海科技馆",
            time(9, 0),
            time(17, 0),
            category="museum",
            duration=480,
        ),
        _visit(
            "food-dinner-ph-d8",
            "晚饭（自由安排）",
            time(19, 0),
            time(20, 30),
            category="food",
        ),
        day=8,
    )
    notes = close_out_response(plan)
    assert [i.item_id for i in plan.days[0].items] == ["v18", "food-dinner-ph-d8"]
    assert [(u.name, u.reason) for u in plan.unplaced] == [
        ("上海科技馆", "yield_full_day")
    ]
    assert any("整日件" in str(n) for n in notes)
    assert _errors(plan) == []


def test_response_closes_cruise_to_dinner_to_bund_gaps():
    plan = _plan(
        _visit(
            "v35",
            "黄浦江游览（东方明珠码头）",
            time(17, 15),
            time(19, 15),
            category="theme_park",
            duration=120,
            location=_CRUISE,
        ),
        _visit(
            "food-dinner-ph-d9",
            "上海浦东丽思卡尔顿酒店·FLAIR顶层餐厅酒吧",
            time(19, 15),
            time(20, 45),
            category="food",
            soft_pin=True,
            location=_FLAIR,
        ),
        _visit("v39", "外滩", time(21, 0), time(23, 0), duration=120, location=_BUND),
    )
    assert len(_errors(plan)) >= 2
    notes = close_out_response(plan)
    dinner = next(i for i in plan.days[0].items if i.item_id == "food-dinner-ph-d9")
    assert (dinner.start_time, dinner.end_time, dinner.duration_minutes) == (
        time(19, 45),
        time(20, 30),
        45,
    )
    assert any("通勤腿" in str(n) for n in notes)
    assert _errors(plan) == []


def test_response_closeout_is_idempotent():
    plan = _plan(
        _visit(
            "v35",
            "黄浦江游览（东方明珠码头）",
            time(17, 15),
            time(19, 15),
            category="theme_park",
            duration=120,
            location=_CRUISE,
        ),
        _visit(
            "food-dinner-ph-d9",
            "晚饭（自由安排）",
            time(19, 15),
            time(20, 45),
            category="food",
            soft_pin=True,
            location=_FLAIR,
        ),
        _visit("v39", "外滩", time(21, 0), time(23, 0), duration=120, location=_BUND),
    )
    first = close_out_response(plan)
    snapshot = [(i.item_id, i.start_time, i.end_time) for i in plan.days[0].items]
    assert first
    assert close_out_response(plan) == []
    assert [
        (i.item_id, i.start_time, i.end_time) for i in plan.days[0].items
    ] == snapshot


def test_response_drops_meal_when_no_slot_fits_legs():
    plan = _plan(
        _visit(
            "v35",
            "黄浦江游览（东方明珠码头）",
            time(18, 0),
            time(20, 30),
            category="theme_park",
            duration=150,
            location=_CRUISE,
        ),
        _visit(
            "food-dinner-ph-d9",
            "晚饭（自由安排）",
            time(20, 30),
            time(22, 0),
            category="food",
            soft_pin=True,
            location=_FLAIR,
        ),
        _visit("v39", "外滩", time(21, 20), time(23, 59), duration=159, location=_BUND),
    )
    notes = close_out_response(plan)
    assert all(i.item_id != "food-dinner-ph-d9" for i in plan.days[0].items)
    assert any("未排入" in str(n) for n in notes)
    assert _errors(plan) == []
