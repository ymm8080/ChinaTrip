# -*- coding: utf-8 -*-
"""R70d：「回城链挂回景区卡」不得清掉夹在中间的真回城卡。

会话 222e47ff 第 3 天（经真实读盘接口复现）：远郊景点后跟一张锚定占位午饭，
leg_pairs 给景点的是同址步行对、没有回城链 → _lift_return_over_placeholders
把回城链挂回景点（正确），再把景点到下一站之间的卡整段清空——区间里夹着
真回城卡 access-return-*，班次明细被一并清掉且无人补回（R70b 的自愈在
annotate 开头，先于这一步）。修=该清除循环只豁免回城卡——桥卡/打车卡被这里
清掉是下游按卡面时刻重推导的前置，不在豁免内。
"""

from datetime import time

from app.services.itinerary import annotate_legs
from app.services.itinerary.legs import RETURN_CARD_PREFIX, attach_return_cards
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem

DEPS = ["14:30", "15:30", "16:30"]


def _wall(**kw):
    """慕田峪形状：带完整接驳档案（annotate 经班次档案重挂回城链）。"""
    base = dict(
        item_id="mt",
        name="慕田峪长城",
        category="nature",
        city="北京",
        day=3,
        duration_minutes=240,
        location=GeoPoint(lon=116.5598, lat=40.4267),
        start_time=time(10, 8),
        end_time=time(14, 8),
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


def _lunch_placeholder():
    """锚在景点的占位午饭（真实盘面：继承站点 access_* 档案）。"""
    return VisitItem(
        item_id="food-lunch-ph-d3",
        name="午饭（自由安排）",
        category="food",
        city="北京",
        day=3,
        duration_minutes=60,
        start_time=time(12, 0),
        end_time=time(13, 0),
        anchor_from_prev=True,
        anchor_location=GeoPoint(lon=116.5598, lat=40.4267),
        access_mode="shuttle",
    )


def _next_stop():
    return VisitItem(
        item_id="v2",
        name="北京奥林匹克公园",
        category="attraction",
        city="北京",
        day=3,
        duration_minutes=51,
        location=GeoPoint(lon=116.39, lat=39.99),
        start_time=time(16, 35),
        end_time=time(17, 26),
    )


def _plan(items):
    return ItineraryPlan(
        itinerary_id="x",
        cities=["北京"],
        days=[DayPlan(day=3, base_city="北京", items=items)],
        assumptions=[],
    )


def _return_card(out):
    return next(
        i
        for d in out.days
        for i in d.items
        if str(i.item_id).startswith(RETURN_CARD_PREFIX)
    )


def test_return_card_between_site_and_next_stop_survives_full_annotate():
    site = _wall()
    plan = _plan([site, _lunch_placeholder(), _next_stop()])
    annotate_legs(plan)  # 首轮：回城链挂回景点（与真实盘面同形）
    assert (site.next_leg_detail or {}).get("direction") == "return"
    out = attach_return_cards(plan)  # 投影出带明细的回城卡（出站副本同形）
    card = _return_card(out)
    assert (card.next_leg_detail or {}).get("direction") == "return"
    assert card.next_leg_detail.get("departures") == DEPS

    annotate_legs(out)  # 出站填充管线尾部的全量 annotate

    # 夹在景点与下一站之间的真回城卡：班次明细原样保留
    assert (card.next_leg_detail or {}).get("direction") == "return"
    assert card.next_leg_detail.get("departures") == DEPS


def test_same_venue_placeholder_still_hidden():
    """豁免只给渲染件：同址占位卡上的同一段回城腿照旧隐藏。"""
    lunch = _lunch_placeholder()
    plan = _plan([_wall(), lunch, _next_stop()])
    annotate_legs(plan)
    assert lunch.distance_to_next_km is None
    assert lunch.next_leg_mode is None


def test_bridge_card_in_range_still_cleared():
    """豁免只给回城卡：桥卡/打车卡被这一步清掉是下游重推导的前置，不得一并豁免。"""
    bridge = VisitItem(
        item_id="leg-bridge-d3-9",
        name="🚕 乘车前往下一站·约61分钟",
        category="transfer",
        city="北京",
        day=3,
        synthetic=True,
        start_time=time(16, 21),
        end_time=time(16, 35),
        distance_to_next_km=1.0,
        next_leg_mode="taxi",
        next_leg_minutes=61,
        next_walk_minutes=1,
        next_leg_cost_cny=0,
        leg_source="estimate",
    )
    site = _wall()
    plan = _plan([site, _lunch_placeholder(), bridge, _next_stop()])
    annotate_legs(plan)
    assert (site.next_leg_detail or {}).get("direction") == "return"  # 本步确实触发
    assert bridge.next_leg_minutes is None  # 过时字段照旧被清，交下游重推导
    assert bridge.next_leg_cost_cny is None


def _stored_return_card():
    """线上存盘形状（会话 222e47ff day3 现状）：回城卡无坐标，明细带 owner_item_id。"""
    return VisitItem(
        item_id="access-return-mt",
        name="回城",
        category="transfer",
        city="北京",
        day=3,
        synthetic=True,
        start_time=time(14, 30),
        end_time=time(16, 8),
        duration_minutes=98,
        next_leg_detail={
            "mode": "access",
            "direction": "return",
            "owner_item_id": "mt",
            "depart_time": "14:30",
            "departures": ["14:30", "15:30", "16:30"],
        },
    )


def test_stored_return_card_behind_read_path_lunch_survives_full_annotate():
    """线上实录（会话 222e47ff day3 响应副本）：存盘里没有午饭，但读盘路径给远郊
    景点补了一张同址占位午饭，夹在景点与引擎落盘回城卡之间——原码正是在这个
    形状下把回城卡明细清空（没有这张午饭时景点能直接配到下一站，不触发）。
    """
    card = _stored_return_card()
    plan = _plan([_wall(), _lunch_placeholder(), card, _next_stop()])
    annotate_legs(plan)
    det = card.next_leg_detail or {}
    assert det.get("direction") == "return"
    assert det.get("departures") == DEPS
    assert det.get("owner_item_id") == "mt"
