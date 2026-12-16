# -*- coding: utf-8 -*-
"""铁律 1 同址餐饮融合嵌套（2026-11-14）+ _meal_anchor 容纳宿主补锚回归。

案：第2天 798艺术区 17:25-20:45，晚饭（自由安排）food-dinner-ph-d2
19:00-20:30。嵌套餐位时间已完全包含在宿主窗内，此前 _meal_anchor 因
``end > limit`` 跳过容纳卡 → anchor_location 落空 →
rules.is_same_venue_food_pair 无坐标可证 → 规则 1 误判双订。现锚回容纳
宿主，rule 1 嵌套豁免生效。
"""

from datetime import time

from app.services.agent.plan import _dinner_placeholder, _meal_anchor
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem
from app.services.itinerary.rules import validate_plan

_ART_798 = GeoPoint(lon=116.49469993457899, lat=39.984133251365485)
_X = GeoPoint(lon=116.39, lat=39.9)


def _v6() -> VisitItem:
    return VisitItem(
        item_id="v6",
        name="798艺术区",
        category="gallery",
        city="北京",
        day=2,
        location=_ART_798,
        start_time=time(17, 25),
        end_time=time(20, 45),
        duration_minutes=200,
    )


def test_meal_anchor_prefers_containing_host_over_end_before_limit():
    day = DayPlan(day=2, base_city="北京", items=[_v6()])
    _addr, _addr_en, loc = _meal_anchor(day, time(19, 0))
    assert loc == _ART_798


def test_meal_anchor_falls_back_to_last_ending_before_when_not_containing():
    # 宿主在 at 之前结束（非嵌套）→ 仍取前一站
    v = _v6().model_copy(update={"end_time": time(18, 0), "duration_minutes": 90})
    day = DayPlan(day=2, base_city="北京", items=[v])
    _addr, _addr_en, loc = _meal_anchor(day, time(19, 0))
    assert loc == _ART_798


def test_meal_anchor_skips_hotel_as_containing_host():
    hotel = VisitItem(
        item_id="h",
        name="酒店",
        category="hotel",
        city="北京",
        day=2,
        location=_X,
        start_time=time(0, 0),
        end_time=time(23, 59),
    )
    day = DayPlan(day=2, base_city="北京", items=[hotel])
    _addr, _addr_en, loc = _meal_anchor(day, time(19, 0))
    assert loc is None  # 酒店不作锚宿主；且同址判据本就不认 hotel
    # 关键断言：不因 hotel 含窗而优先于真实观光宿主
    other = _v6()
    day2 = DayPlan(day=2, base_city="北京", items=[hotel, other])
    _a, _b, loc2 = _meal_anchor(day2, time(19, 0))
    assert loc2 == _ART_798


def test_rule1_nested_placeholder_dinner_exempt_end_to_end():
    """晚饭（自由安排）嵌进同址观光窗 + 锚回宿主 → 规则 1 无违规。"""
    day = DayPlan(day=2, base_city="北京", items=[_v6()])
    ph = _dinner_placeholder(day, (time(19, 0), time(20, 30)), city="北京")
    assert ph.item_id == "food-dinner-ph-d2"
    assert ph.anchor_location == _ART_798  # _meal_anchor 补锚到容纳宿主
    day.items.append(ph)
    plan = ItineraryPlan(itinerary_id="it-test", cities=["北京"], days=[day])
    report = validate_plan(plan, poi_hours=[])
    assert not [v for v in report.violations if v.rule_id == 1], report.violations
    assert report.ok
