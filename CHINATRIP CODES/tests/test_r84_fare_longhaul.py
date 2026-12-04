# -*- coding: utf-8 -*-
"""R84 价目表远途档 + 计价绕行（2026-12-04）。

①estimate_taxi_fare 远途档：计价里程 >15km 部分按 1.5×里程价（空驶费
类级近似）；②直线 km 的打车腿按 ×TAXI_DETOUR_FACTOR 折算计价里程
（fares 文档口径落地到 legs/bridges 调用点）；③计价里程 >50km 的长途
腿附「议价/专线」提示（普通腿与纯打车回城同口径）。
"""

from datetime import time

from app.services.itinerary.fares import TAXI_DETOUR_FACTOR, estimate_taxi_fare
from app.services.itinerary.legs import annotate_legs
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)


def _v(item_id, name, lon, lat, **kw):
    base = dict(
        item_id=item_id,
        name=name,
        city="北京",
        day=1,
        duration_minutes=60,
        category="sight",
        location=GeoPoint(lon=lon, lat=lat),
        start_time=time(9, 0),
        end_time=time(10, 0),
    )
    base.update(kw)
    return VisitItem(**base)


def test_long_haul_tier_beyond_15km():
    """远途档分段：15km 内旧口径不变，超出部分 1.5×里程价。"""
    assert estimate_taxi_fare("北京", 10) == 29  # 短途不受影响（既有口径）
    assert estimate_taxi_fare("北京", 15) == 41  # 13 + 12×2.3 = 40.6 → 41
    assert estimate_taxi_fare("北京", 20) == 58  # 40.6 + 5×3.45 = 57.85 → 58
    # 慕田峪级 70km：13 + 12×2.3 + 55×3.45 = 230.35 → 230
    # （旧单线性段 167，低估约 27%）
    assert estimate_taxi_fare("北京", 70) == 230


def test_taxi_leg_bills_detoured_km_and_long_haul_note():
    """直线 ~58.7km 的天安门→慕田峪腿：按 ×1.2=70.4km 计价 + 长途提示。"""
    a = _v("td", "天安门广场", 116.4103, 39.9115)
    b = _v(
        "mt",
        "慕田峪长城",
        116.5598,
        40.4267,
        start_time=time(11, 0),
        end_time=time(12, 0),
    )
    plan = ItineraryPlan(
        itinerary_id="x",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=[a, b])],
        assumptions=[],
    )
    annotate_legs(plan)
    assert a.next_leg_mode == "taxi"
    assert a.next_leg_cost_cny == estimate_taxi_fare(
        "北京", a.distance_to_next_km * TAXI_DETOUR_FACTOR
    )
    assert a.next_leg_cost_note and "议价" in a.next_leg_cost_note


def test_mid_range_leg_has_no_long_haul_note():
    """市内短途腿：计价不变（起步价）、无长途提示。"""
    a = _v("td", "天安门广场", 116.4103, 39.9115)
    b = _v("gg", "故宫博物院", 116.4097, 39.9255, start_time=time(11, 0))
    plan = ItineraryPlan(
        itinerary_id="x",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=[a, b])],
        assumptions=[],
    )
    annotate_legs(plan)
    assert a.next_leg_mode == "taxi"
    assert a.next_leg_cost_cny == 13  # 1.87×1.2=2.2km < 起步 3km
    assert not a.next_leg_cost_note


def test_tail_return_bills_detoured_km_and_notes():
    """纯打车回城（R49 路径）：直线 km ×1.2 计价，长途附议价提示。"""
    mt = _v(
        "mt",
        "慕田峪长城",
        116.5598,
        40.4267,
        start_time=time(11, 8),
        end_time=time(14, 8),
        duration_minutes=180,
    )
    plan = ItineraryPlan(
        itinerary_id="x",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=[mt])],
        assumptions=[],
    )
    annotate_legs(plan)
    assert mt.next_leg_mode == "taxi"
    detail = mt.next_leg_detail or {}
    assert detail.get("direction") == "return"
    assert mt.next_leg_cost_cny == estimate_taxi_fare(
        "北京", mt.distance_to_next_km * TAXI_DETOUR_FACTOR
    )
    assert mt.next_leg_cost_note and "议价" in mt.next_leg_cost_note
