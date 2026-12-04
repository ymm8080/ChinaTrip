# -*- coding: utf-8 -*-
"""R70b：全量 annotate 不得清回城卡（班次明细/尾段腿），库存裸卡自愈。

R66 遗留观察实证（2026-11-30 会话 c03ec5d9 day8 库存）：access-return-v23
的 next_leg_detail 与尾段腿字段全为 None——attach_return_cards 只在出
站副本幂等重建（session/DB 不落卡），引擎落盘卡被 heal 全量 annotate
的 _clear_leg 清掉后没有任何机制补回。守门：
① 豁免：annotate 跳过 access-return-*（明细/尾段腿原样保留）；
② 自愈：库里已有的裸回城卡按被投影景区卡明细重建（幂等、不覆盖非空）。
"""

from datetime import time

from app.services.itinerary import annotate_legs
from app.services.itinerary.legs import (
    RETURN_CARD_PREFIX,
    attach_return_cards,
)
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem


def _wall(**kw):
    """慕田峪形状：带完整接驳档案（annotate 经班次档案重挂回城链）。"""
    base = dict(
        item_id="mt",
        name="慕田峪长城",
        category="nature",
        city="北京",
        day=8,
        duration_minutes=180,
        location=GeoPoint(lon=116.5598, lat=40.4267),
        start_time=time(10, 8),
        end_time=time(13, 8),
        access_mode="shuttle",
        access_boarding=GeoPoint(lon=116.3982, lat=39.8988),
        access_service_name="前门旅游专线（前门大街北口）",
        access_boarding_stop="前门大街北口（北京旅游集散中心发车点）",
        access_alight_stop="慕田峪长城 P1/P4 停车场",
        access_service_minutes=90,
        access_wait_minutes=10,
        access_last_mile_minutes=8,
        access_return_times=["14:30", "15:30", "16:30"],
    )
    base.update(kw)
    return VisitItem(**base)


def _morning():
    return VisitItem(
        item_id="hotel-morning-d8",
        name="🏨 从酒店出发",
        category="hotel",
        city="北京",
        day=8,
        duration_minutes=30,
        start_time=time(7, 45),
        end_time=time(8, 15),
    )


def _night():
    return VisitItem(
        item_id="hotel-night-d8",
        name="🏨 回酒店·夜间休息",
        category="hotel",
        city="北京",
        day=8,
        duration_minutes=30,
        start_time=time(21, 0),
        end_time=time(21, 30),
    )


def _plan(items):
    return ItineraryPlan(
        itinerary_id="x",
        cities=["北京"],
        days=[DayPlan(day=8, base_city="北京", items=items)],
        assumptions=[],
    )


def test_engine_return_card_detail_survives_full_annotate():
    card = VisitItem(
        item_id=f"{RETURN_CARD_PREFIX}mt",
        name="回城",
        category="transfer",
        city="北京",
        day=8,
        synthetic=True,
        start_time=time(16, 0),
        end_time=time(17, 38),
        duration_minutes=98,
        distance_to_next_km=0.8,
        next_walk_minutes=10,
        leg_source="estimate",
        next_leg_mode="taxi",
        next_leg_minutes=4,
        next_leg_cost_cny=13,
        next_leg_detail={
            "mode": "access",
            "direction": "return",
            "to_city": True,
            "depart_time": "16:00",
            "board_time": "15:46",
            "arrive_time": "17:38",
        },
    )
    plan = _plan([_morning(), _wall(), card, _night()])
    annotate_legs(plan)
    assert (card.next_leg_detail or {}).get("depart_time") == "16:00"
    assert card.next_leg_minutes == 4
    assert card.leg_source == "estimate"
    assert card.distance_to_next_km == 0.8


def test_projected_return_card_survives_heal_annotate():
    plan = _plan([_morning(), _wall(), _night()])
    annotate_legs(plan)  # 挂真链（attach_return_cards 只读现成明细）
    out = attach_return_cards(plan)
    card_before = next(
        i for i in out.days[0].items if i.item_id.startswith(RETURN_CARD_PREFIX)
    )
    before_depart = (card_before.next_leg_detail or {}).get("depart_time")
    assert before_depart
    annotate_legs(out)  # heal 真填餐厅后跑的就是这个全量 annotate
    card = next(
        i for i in out.days[0].items if i.item_id.startswith(RETURN_CARD_PREFIX)
    )
    assert (card.next_leg_detail or {}).get("depart_time") == before_depart


def test_bare_store_card_detail_heals_from_owner_site():
    card = VisitItem(
        item_id=f"{RETURN_CARD_PREFIX}mt",
        name="回城",
        category="transfer",
        city="北京",
        day=8,
        synthetic=True,
        start_time=time(16, 0),
        end_time=time(17, 38),
        duration_minutes=98,
    )  # 历史裸卡：明细被旧 annotate 清掉
    wall = _wall(
        distance_to_next_km=60.27,
        next_leg_mode="access",
        next_leg_minutes=142,
        next_leg_detail={
            "mode": "access",
            "direction": "return",
            "to_city": True,
            "service_name": "前门旅游专线（前门大街北口）",
            "depart_time": "15:30",
        },
    )
    plan = _plan([_morning(), wall, card, _night()])
    annotate_legs(plan)
    detail = card.next_leg_detail or {}
    assert detail.get("depart_time") == "15:30"
    assert detail.get("owner_item_id") == "mt"
    assert detail.get("to_city") is True


def test_heal_never_overwrites_existing_detail():
    card = VisitItem(
        item_id=f"{RETURN_CARD_PREFIX}mt",
        name="回城",
        category="transfer",
        city="北京",
        day=8,
        synthetic=True,
        start_time=time(16, 0),
        end_time=time(17, 38),
        duration_minutes=98,
        next_leg_detail={"direction": "return", "depart_time": "16:00"},
    )
    wall = _wall(
        next_leg_detail={
            "mode": "access",
            "direction": "return",
            "depart_time": "15:30",
        }
    )
    plan = _plan([_morning(), wall, card, _night()])
    annotate_legs(plan)
    assert card.next_leg_detail.get("depart_time") == "16:00"
