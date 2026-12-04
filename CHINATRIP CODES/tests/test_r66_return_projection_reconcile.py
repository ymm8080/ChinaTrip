# -*- coding: utf-8 -*-
"""R66（2026-11-30 用户实报 DAY8 DATA CONFLICT）：同一回程两行两个口径。

attach_return_cards 投影时清掉的景区卡回城腿行，被出站填充管线尾部的
全量 annotate 重算回魂——页面上「慕田峪卡 60km·接驳 142 分钟（链合计，
含候车）」与「15:30 回城卡·98 分钟（步行+车程）」并存。fast_turn 快
路径不重投影时，引擎落盘的 access-return-* 卡与腿行同屏同理。守门：
投影卡在场 → 非投影条目不得再渲染 return 腿行（明细保留）。
"""

from datetime import time

from app.api import plan as planmod
from app.services.itinerary import annotate_legs
from app.services.itinerary.legs import (
    RETURN_CARD_PREFIX,
    attach_return_cards,
    reconcile_return_projection,
)
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem


def _wall(**kw):
    """慕田峪形状：带完整接驳档案（annotate 全量后经班次库重挂回城链）。"""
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


class _Session:
    session_id = "r66-reconcile"


def _healed_projection_plan():
    """投影后又被全量 annotate 回魂的响应副本形状（用户实报的冲突盘）。"""
    plan = _plan([_morning(), _wall(), _night()])
    annotate_legs(plan)  # 真实回城链（班次库）——attach_return_cards 只读现成明细
    out = attach_return_cards(plan)
    day = out.days[0]
    card_ids = [
        i.item_id for i in day.items if i.item_id.startswith(RETURN_CARD_PREFIX)
    ]
    assert card_ids == [f"{RETURN_CARD_PREFIX}mt"], card_ids
    site = next(i for i in day.items if i.item_id == "mt")
    assert site.distance_to_next_km is None  # 投影时已清
    assert site.return_hint  # 只留回城提示行
    # heal 真填进餐厅后跑的就是这个全量 annotate——腿行在这步回魂
    annotate_legs(out)
    site = next(i for i in out.days[0].items if i.item_id == "mt")
    assert site.distance_to_next_km is not None  # 回魂复现（防夹具失真）
    detail = site.next_leg_detail or {}
    assert detail.get("direction") == "return"
    return out


def test_reconcile_clears_ghost_leg_row_but_keeps_detail():
    plan = _healed_projection_plan()
    reconcile_return_projection(plan)
    site = next(i for i in plan.days[0].items if i.item_id == "mt")
    assert site.distance_to_next_km is None
    assert site.next_leg_minutes is None
    assert site.next_leg_mode is None
    assert site.next_leg_cost_cny is None
    # 明细保留：投影重建/点选返程班次重排还要用
    assert (site.next_leg_detail or {}).get("direction") == "return"
    assert site.return_hint
    # 唯一可见回城 = 独立卡（单渲染面）
    card = next(
        i for i in plan.days[0].items if i.item_id.startswith(RETURN_CARD_PREFIX)
    )
    assert card.start_time is not None
    assert card.duration_minutes and card.duration_minutes > 0


def test_reconcile_with_engine_card_fast_turn_shape():
    """fast_turn 不重投影：引擎落盘卡与景区卡腿行同屏 → 腿行归并、卡保留。"""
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
            "board_time": "14:46",
            "arrive_time": "17:08",
            "walk_minutes": 8,
            "wait_minutes": 44,
            "service_minutes": 90,
            "taxi_minutes": 0,
            "taxi_km": 0.0,
        },
    )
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
    )
    plan = _plan([_morning(), wall, engine_card, _night()])
    reconcile_return_projection(plan)
    site = next(i for i in plan.days[0].items if i.item_id == "mt")
    assert site.distance_to_next_km is None
    assert site.next_leg_minutes is None
    assert site.next_leg_detail.get("depart_time") == "15:30"  # 明细保留
    card = next(
        i for i in plan.days[0].items if i.item_id.startswith(RETURN_CARD_PREFIX)
    )
    assert card.start_time == time(16, 0)  # 引擎卡原样保留
    assert card.duration_minutes == 98


def test_reconcile_spares_days_without_projection_card():
    """无回城卡的天零动作（保守：不动任何腿）。"""
    wall = _wall(
        distance_to_next_km=60.27,
        next_leg_mode="access",
        next_leg_minutes=142,
        next_leg_detail={
            "mode": "access",
            "direction": "return",
            "to_city": True,
            "depart_time": "15:30",
        },
    )
    leg = VisitItem(
        item_id="v9",
        name="前门大街",
        category="sight",
        city="北京",
        day=8,
        duration_minutes=60,
        location=GeoPoint(lon=116.3982, lat=39.8988),
        start_time=time(18, 24),
        end_time=time(19, 24),
        distance_to_next_km=1.2,
        next_leg_mode="taxi",
        next_leg_minutes=9,
    )
    plan = _plan([_morning(), wall, leg, _night()])
    reconcile_return_projection(plan)
    site = next(i for i in plan.days[0].items if i.item_id == "mt")
    assert site.distance_to_next_km == 60.27
    assert site.next_leg_minutes == 142
    assert leg.distance_to_next_km == 1.2
    assert leg.next_leg_mode == "taxi"


def test_reconcile_spares_outbound_and_nonreturn_legs():
    """direction=return 之外（晨卡去程链等）不误清。"""
    plan = _healed_projection_plan()
    morning = next(i for i in plan.days[0].items if i.item_id == "hotel-morning-d8")
    morning.distance_to_next_km = 59.52
    morning.next_leg_mode = "access"
    morning.next_leg_minutes = 129
    morning.next_leg_detail = {
        "mode": "access",
        "direction": "outbound",
        "depart_time": "08:30",
    }
    reconcile_return_projection(plan)
    assert morning.distance_to_next_km == 59.52
    assert morning.next_leg_minutes == 129
    assert (morning.next_leg_detail or {}).get("direction") == "outbound"


def test_with_free_meal_fill_reconciles_after_heal(monkeypatch):
    """接线行为：_with_free_meal_fill 交付前腿行回魂必须已被对账。"""
    plan = _healed_projection_plan()
    monkeypatch.setattr(planmod, "heal_free_meal_cards", lambda sn: None)
    out = planmod._with_free_meal_fill(plan, _Session())
    site = next(i for i in out.days[0].items if i.item_id == "mt")
    assert site.distance_to_next_km is None
    assert site.next_leg_minutes is None
    assert (site.next_leg_detail or {}).get("direction") == "return"


def test_fill_wiring_guard():
    """源码门：_with_free_meal_fill 内 scrub 之后必须跑投影对账（防回潮）。"""
    import inspect

    src = inspect.getsource(planmod._with_free_meal_fill)
    assert "reconcile_return_projection" in src
    assert src.index("_scrub_bdt(") < src.index("reconcile_return_projection(")
