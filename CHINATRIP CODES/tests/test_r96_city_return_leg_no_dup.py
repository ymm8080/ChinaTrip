# -*- coding: utf-8 -*-
"""R96：城市日末站「回城（打车回市区）」卡与宿主页脚上限腿同屏重复。

用户实报 2026-12-05 `it-35388ff7afd7` DAY3：798 艺术区散场后同时出现
`20:42 回酒店最多约 1 小时（酒店信息缺失，按上限估算）`（宿主页脚）与
`20:42 🚌 回城（打车回市区） / 🚕 打车 11.6 km · 约 28 分钟 → 市区`
（回城卡）——同一段回程两行。

根因：`reconcile_return_projection` 只清 `next_leg_detail.direction=="return"`
的宿主；出站填充管线的全量 annotate 会把纯打车回程从「回城链」重写成
「回酒店上限腿」（direction 丢失 + next_leg_hotel_missing=True），旧判据
漏放行。修法：当天存在 `access-return-<item_id>` 卡即认领宿主（类级判据），
并连 `next_leg_hotel_missing` 一起清（前端 hasKm 认它）。
"""

from datetime import time

from app.services.itinerary.legs import (
    RETURN_CARD_PREFIX,
    reconcile_return_projection,
)
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem

DAY = 3


def _plan(items):
    return ItineraryPlan(
        itinerary_id="it-35388ff7afd7",
        cities=["北京"],
        days=[DayPlan(day=DAY, base_city="北京", items=items)],
        assumptions=[],
    )


def _site(**kw):
    base = dict(
        item_id="v10",
        name="798艺术区",
        category="gallery",
        city="北京",
        day=DAY,
        duration_minutes=210,
        location=GeoPoint(lon=116.495, lat=39.984),
        start_time=time(17, 12),
        end_time=time(20, 42),
    )
    base.update(kw)
    return VisitItem(**base)


def _return_card():
    return VisitItem(
        item_id=f"{RETURN_CARD_PREFIX}v10",
        name="🚌 回城（打车回市区）",
        category="transfer",
        city="北京",
        day=DAY,
        synthetic=True,
        start_time=time(20, 42),
        end_time=time(21, 10),
        duration_minutes=28,
        next_leg_detail={
            "mode": "taxi",
            "direction": "return",
            "taxi_km": 11.59,
            "taxi_minutes": 28,
            "next_stop": "市区",
            "depart_time": "20:42",
            "arrive_time": "21:10",
        },
    )


def _hotel():
    return VisitItem(
        item_id="hotel-night-d3",
        name="🏨 回酒店·夜间休息",
        category="hotel",
        city="北京",
        day=DAY,
        duration_minutes=60,
        start_time=time(21, 12),
        end_time=time(22, 12),
    )


def _healed_day():
    """annotate 全量重算后的形状：宿主腿被改写成「回酒店上限腿」。"""
    site = _site(
        next_leg_mode="taxi",
        next_leg_minutes=60,
        next_leg_hotel_missing=True,
        next_leg_detail={"mode": "taxi"},
    )
    return _plan([site, _return_card(), _hotel()])


def test_owner_footer_cleared_even_when_detail_direction_lost():
    plan = _healed_day()
    reconcile_return_projection(plan)
    site = next(i for i in plan.days[0].items if i.item_id == "v10")
    assert site.distance_to_next_km is None
    assert site.next_leg_mode is None
    assert site.next_leg_minutes is None
    # R96：上限腿标记也要清——前端 hasKm 认它（公里未知也出腿行）
    assert site.next_leg_hotel_missing is False
    # 回城卡是唯一可见回程
    cards = [i for i in plan.days[0].items if i.item_id.startswith(RETURN_CARD_PREFIX)]
    assert [c.item_id for c in cards] == [f"{RETURN_CARD_PREFIX}v10"]


def test_hint_text_falls_back_to_card_detail():
    """宿主 detail 被改写后，hint 从回城卡明细出文案（时刻=卡面钳值）。"""
    plan = _healed_day()
    reconcile_return_projection(plan)
    site = next(i for i in plan.days[0].items if i.item_id == "v10")
    assert site.return_hint == "🚌 回城 20:42 · 约 21:10"


def test_forward_legs_on_same_day_untouched():
    """同日其它条目的正常前进腿不受影响（只认领回城卡宿主）。"""
    site = _site(
        next_leg_mode="taxi",
        next_leg_minutes=60,
        next_leg_hotel_missing=True,
        next_leg_detail={"mode": "taxi"},
    )
    gugong = VisitItem(
        item_id="v9",
        name="故宫博物院",
        category="museum",
        city="北京",
        day=DAY,
        duration_minutes=120,
        start_time=time(14, 30),
        end_time=time(16, 30),
        distance_to_next_km=9.75,
        next_leg_mode="taxi",
        next_leg_minutes=30,
        next_leg_detail={"mode": "taxi"},
    )
    plan = _plan([gugong, site, _return_card(), _hotel()])
    reconcile_return_projection(plan)
    assert gugong.distance_to_next_km == 9.75
    assert gugong.next_leg_minutes == 30


def test_days_without_return_card_untouched():
    site = _site(
        next_leg_mode="taxi",
        next_leg_minutes=60,
        next_leg_hotel_missing=True,
        next_leg_detail={"mode": "taxi"},
    )
    plan = _plan([site, _hotel()])
    reconcile_return_projection(plan)
    assert site.next_leg_minutes == 60
    assert site.next_leg_hotel_missing is True


def test_nested_dinner_to_hotel_cap_cleared():
    """R96b（it-665d00e2bea1 Day6）：宿主窗口内嵌套晚餐的「回酒店上限腿」
    与回城卡同屏——嵌套件不承担回程，可见腿清掉。"""
    dinner = VisitItem(
        item_id="food-dinner-ph-d6",
        name="晚饭（自由安排）",
        category="food",
        city="西安",
        day=DAY,
        start_time=time(19, 5),
        end_time=time(20, 35),
        duration_minutes=90,
        anchor_from_prev=True,
        next_leg_mode="taxi",
        next_leg_minutes=60,
        next_leg_hotel_missing=True,
        next_leg_detail={"mode": "taxi", "hotel_missing": True, "to_hotel": True},
    )
    site = _site(
        start_time=time(18, 5),
        end_time=time(21, 5),
        next_leg_mode="taxi",
        next_leg_minutes=60,
        next_leg_hotel_missing=True,
        next_leg_detail={"mode": "taxi", "hotel_missing": True, "to_hotel": True},
    )
    plan = _plan([site, dinner, _return_card(), _hotel()])
    reconcile_return_projection(plan)
    assert dinner.next_leg_hotel_missing is False
    assert dinner.next_leg_minutes is None
    assert dinner.next_leg_mode is None
    assert dinner.distance_to_next_km is None


def test_nested_to_hotel_outside_owner_window_kept():
    """回城后另去景点（Day1 南锣鼓巷）里嵌套晚餐的「回酒店」腿是真最后一段，
    不在宿主窗口内 → 不动。"""
    dinner = VisitItem(
        item_id="food-dinner-ph-d1",
        name="晚饭（自由安排）",
        category="food",
        city="北京",
        day=DAY,
        start_time=time(19, 5),
        end_time=time(20, 35),
        duration_minutes=90,
        anchor_from_prev=True,
        next_leg_mode="taxi",
        next_leg_minutes=60,
        next_leg_hotel_missing=True,
        next_leg_detail={"mode": "taxi", "hotel_missing": True, "to_hotel": True},
    )
    night_site = VisitItem(
        item_id="v2",
        name="南锣鼓巷",
        category="historic",
        city="北京",
        day=DAY,
        start_time=time(16, 46),
        end_time=time(21, 46),
        duration_minutes=90,
    )
    site = _site(start_time=time(10, 8), end_time=time(14, 8))
    plan = _plan([site, _return_card(), night_site, dinner, _hotel()])
    reconcile_return_projection(plan)
    assert dinner.next_leg_hotel_missing is True
    assert dinner.next_leg_minutes == 60
