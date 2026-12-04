# -*- coding: utf-8 -*-
"""R66b：响应投影回城卡的班次明细在全量 annotate 后必须保留。

R66 收尾遗留：heal 尾部全量 annotate 会把 attach_return_cards 刚建好的
投影回城卡（detail 带 owner_item_id 指回景区卡）连 detail 一起清——卡面
start/end 保留但班次列表/购票链接/候车信息全空。leg_pairs 不以回城卡成对，
清了没有回写方。R70b（a2a0b399）随后把豁免扩大到全部 access-return-*，
引擎落盘卡（detail 无 owner_item_id）同样保留字段；R66b 的「仅 owner」
分支不可达，2026-12-01 删——第三测按现行语义断言。
"""

from datetime import time

from app.services.itinerary import annotate_legs
from app.services.itinerary.legs import (
    RETURN_CARD_PREFIX,
    attach_return_cards,
    reconcile_return_projection,
)
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem


def _wall(**kw):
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


def _projection_card():
    """投影回城卡（attach_return_cards 产物形状：detail 带 owner_item_id）。"""
    plan = _plan([_wall(), _night()])
    annotate_legs(plan)
    out = attach_return_cards(plan)
    card = next(
        i for i in out.days[0].items if i.item_id.startswith(RETURN_CARD_PREFIX)
    )
    assert card.next_leg_detail is not None
    assert card.next_leg_detail.get("owner_item_id") == "mt"
    return out


def _card_of(plan):
    return next(
        i for i in plan.days[0].items if i.item_id.startswith(RETURN_CARD_PREFIX)
    )


def test_projection_card_detail_survives_full_annotate():
    out = _projection_card()
    before = dict(_card_of(out).next_leg_detail or {})
    assert before.get("depart_time")
    annotate_legs(out)  # heal 真填进餐厅后跑的就是这个全量 annotate
    det = _card_of(out).next_leg_detail or {}
    assert det.get("owner_item_id") == "mt"
    assert det.get("depart_time") == before.get("depart_time")
    assert det.get("board_time") == before.get("board_time")
    assert det.get("booking_url") == before.get("booking_url")
    # R66 对账对投影卡零动作（回归钉）
    reconcile_return_projection(out)
    assert (_card_of(out).next_leg_detail or {}).get("owner_item_id") == "mt"


def test_engine_card_without_owner_kept_by_r70b_exemption():
    """引擎落盘回城卡（detail 无 owner_item_id）按 R70b 全量豁免保留字段：

    R66b 当年「照旧清腿」的断言已被 R70b 的行为变更取代（其分支不可达，
    2026-12-01 删）；本测按现行语义钉：字段保留 + 景区卡收口重挂回城链。
    """
    engine_card = VisitItem(
        item_id=f"{RETURN_CARD_PREFIX}mt",
        name="回城",
        category="transfer",
        city="北京",
        day=8,
        synthetic=True,
        start_time=time(16, 0),
        end_time=time(17, 38),
        duration_minutes=98,
        next_leg_detail={"mode": "access", "depart_time": "16:00"},
        distance_to_next_km=1.0,
        next_leg_mode="taxi",
    )
    plan = _plan([_wall(), engine_card, _night()])
    annotate_legs(plan)
    card = next(
        i for i in plan.days[0].items if i.item_id.startswith(RETURN_CARD_PREFIX)
    )
    assert card.next_leg_detail == {"mode": "access", "depart_time": "16:00"}
    assert card.distance_to_next_km == 1.0
    assert card.next_leg_mode == "taxi"
    # 景区卡照常经班次库重挂回城链（引擎卡不挡收口）
    wall = next(i for i in plan.days[0].items if i.item_id == "mt")
    assert (wall.next_leg_detail or {}).get("direction") == "return"


def test_projection_card_then_reconcile_roundtrip():
    """投影 → 全量 annotate → 对账：卡面 detail 与景区卡 hint 双全（线上形状）。"""
    out = _projection_card()
    annotate_legs(out)
    reconcile_return_projection(out)
    det = _card_of(out).next_leg_detail or {}
    assert det.get("owner_item_id") == "mt"
    site = next(i for i in out.days[0].items if i.item_id == "mt")
    assert site.distance_to_next_km is None
    assert site.return_hint
    assert (site.next_leg_detail or {}).get("direction") == "return"
