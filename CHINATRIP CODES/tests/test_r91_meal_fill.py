# -*- coding: utf-8 -*-
"""R91：占位餐卡在路线/时刻语境确定后再物化普通餐厅。"""

from __future__ import annotations

from datetime import time
from types import SimpleNamespace

from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem
from app.services.trip_solver.assembly.meal_fill import fill_placeholder_meals
from app.services.trip_solver.types import FactSnapshot


def _sight(item_id, name, *, start, end, lon, lat, city="上海") -> VisitItem:
    loc = GeoPoint(lon=lon, lat=lat)
    return VisitItem(
        item_id=item_id,
        name=name,
        city=city,
        day=1,
        category="park",
        start_time=start,
        end_time=end,
        duration_minutes=(end.hour * 60 + end.minute)
        - (start.hour * 60 + start.minute),
        location=loc,
        anchor_location=loc,
    )


def _meal(item_id, *, start, end) -> VisitItem:
    return VisitItem(
        item_id=item_id,
        name="午餐",
        name_en="Lunch",
        city="上海",
        day=1,
        category="food",
        start_time=start,
        end_time=end,
        duration_minutes=(end.hour * 60 + end.minute)
        - (start.hour * 60 + start.minute),
    )


def _snapshot(*candidates) -> FactSnapshot:
    return FactSnapshot(
        schema_version=2,
        request=SimpleNamespace(days=1, cities=("上海",)),
        candidates=tuple(candidates),
    )


def _plan(*items) -> ItineraryPlan:
    return ItineraryPlan(
        itinerary_id="it-r91-meal",
        cities=["上海"],
        days=[DayPlan(day=1, base_city="上海", items=list(items))],
    )


def test_placeholder_meal_is_materialized_after_route_known():
    sight_a = _sight(
        "v1", "上午园", start=time(9, 0), end=time(12, 0), lon=121.47, lat=31.23
    )
    sight_b = _sight(
        "v2", "下午园", start=time(13, 0), end=time(17, 0), lon=121.49, lat=31.25
    )
    meal = _meal("meal-lunch-1", start=time(12, 0), end=time(13, 0))
    plan = _plan(sight_a, meal, sight_b)

    near = SimpleNamespace(
        cid="r-near",
        name="近店·午餐",
        poi_id="poi-near",
        category="food",
        meal_slot="lunch",
        lon=121.4805,
        lat=31.245,
        quality=4.5,
        rating_count=100,
        city="上海",
        opening_hours="10:30-21:00",
        address="近店地址",
    )
    far = SimpleNamespace(
        cid="r-far",
        name="远店·午餐",
        poi_id="poi-far",
        category="food",
        meal_slot="lunch",
        lon=121.60,
        lat=31.40,
        quality=4.9,
        rating_count=9999,
        city="上海",
        opening_hours="10:00-22:00",
        address="远店地址",
    )

    fill_placeholder_meals(plan, _snapshot(near, far))

    assert meal.poi_id == "poi-near"
    assert meal.address == "近店地址"
    assert meal.location is not None
    assert abs(meal.location.lon - 121.4805) < 1e-6
    assert [i.poi_id for i in plan.days[0].items if i.category == "food"] == [
        "poi-near"
    ]


def test_nested_placeholder_meal_prefers_same_venue_and_stays_without_leg():
    host = _sight(
        "v1", "大景区", start=time(9, 0), end=time(17, 0), lon=121.50, lat=31.20
    )
    host.poi_id = "poi-host"
    meal = _meal("meal-lunch-1", start=time(12, 0), end=time(13, 0))
    plan = _plan(host, meal)

    nested = SimpleNamespace(
        cid="r-nested",
        name="景区内餐厅·午餐",
        poi_id="poi-nested",
        category="food",
        meal_slot="lunch",
        same_venue="poi-host",
        lon=121.5002,
        lat=31.2001,
        quality=4.0,
        city="上海",
        opening_hours="11:00-14:00",
        address="景区内地址",
    )

    fill_placeholder_meals(plan, _snapshot(nested))

    assert meal.poi_id == "poi-nested"
    assert meal.location is None
    assert meal.anchor_location is None


def test_no_recommended_restaurant_keeps_free_meal_card():
    # R91 餐口径：普通餐厅可参与求解；但没有可推荐/可匹配餐厅时，餐卡
    # 必须退回自由餐卡（无 poi_id、无地址），不能静默消失。
    sight = _sight(
        "v1", "上午园", start=time(9, 0), end=time(12, 0), lon=121.47, lat=31.23
    )
    meal = _meal("meal-lunch-1", start=time(12, 0), end=time(13, 0))
    plan = _plan(sight, meal)

    fill_placeholder_meals(plan, _snapshot())

    assert meal.poi_id is None
    assert meal.address is None
    assert meal.name == "午餐"
    assert meal.location is None
