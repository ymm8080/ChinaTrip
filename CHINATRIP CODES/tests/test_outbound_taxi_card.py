# -*- coding: utf-8 -*-
"""R14：打车段独立成卡——打车应该在酒店（晨卡）和去程卡之间（2026-11-21）。

_plan_for_response 下发副本上有 taxi-board- 卡、
session 本体零打车卡；去程卡副本 detail 的
打车行清零、session 侧保留。
"""

from datetime import time as dtime

from app.services.itinerary.legs import (
    TAXI_BOARD_PREFIX,
    annotate_legs,
    attach_outbound_taxi_cards,
)
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)


def _remote_day():
    mt = VisitItem(
        item_id="v1",
        name="慕田峪长城",
        category="historic",
        city="北京",
        day=1,
        location=GeoPoint(lon=116.5598, lat=40.4267),
        start_time=dtime(10, 8),
        end_time=dtime(13, 28),
        duration_minutes=200,
        access_mode="shuttle",
        access_boarding=GeoPoint(lon=116.3982, lat=39.8988),
        access_service_minutes=98,
        access_taxi_minutes=15,
        access_ride_minutes=90,
        access_last_mile_minutes=8,
        access_boarding_stop="前门大街北口",
        access_service_name="前门旅游专线",
        access_depart_times=["07:30", "08:30", "09:30", "10:30"],
        access_return_times=["14:30", "15:30", "16:30"],
    )
    out = VisitItem(
        item_id="access-out-v1",
        name="🚌 去程 · 前门大街北口 → 班车约98分",
        category="transfer",
        city="北京",
        day=1,
        start_time=dtime(8, 30),
        end_time=dtime(10, 8),
        duration_minutes=98,
        synthetic=True,
        access_mode="access",
        address="前门大街北口",
    )
    ret = VisitItem(
        item_id="access-return-v1",
        name="回城",
        category="transfer",
        city="北京",
        day=1,
        start_time=dtime(14, 30),
        end_time=dtime(16, 8),
        duration_minutes=98,
        synthetic=True,
    )
    morning = VisitItem(
        item_id="hotel-morning-d1",
        name="🏨 从酒店出发",
        category="hotel",
        city="北京",
        day=1,
        location=GeoPoint(lon=116.412, lat=39.91),
        start_time=dtime(7, 15),
        end_time=dtime(7, 15),
    )
    return [morning, out, mt, ret], out, mt, ret


def _plan(items):
    return ItineraryPlan(
        itinerary_id="x",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=list(items))],
        assumptions=[],
    )


def test_taxi_card_between_morning_and_outbound():
    items, out, mt, ret = _remote_day()
    plan = _plan(items)
    annotate_legs(plan)
    d = out.next_leg_detail or {}
    assert d["taxi_minutes"] > 0 and d["taxi_km"] > 0.05
    attach_outbound_taxi_cards(plan)
    day = plan.days[0]
    ids = [i.item_id for i in day.items]
    assert ids == [
        "hotel-morning-d1",
        "taxi-board-v1",
        "access-out-v1",
        "v1",
        "access-return-v1",
    ]
    taxi = day.items[1]
    assert taxi.category == "transfer" and taxi.synthetic
    assert (taxi.end_time.hour, taxi.end_time.minute) == (8, 15)
    assert taxi.start_time < taxi.end_time
    board_arrive = taxi.end_time.hour * 60 + taxi.end_time.minute
    start = taxi.start_time.hour * 60 + taxi.start_time.minute
    # 叫车15+车程15
    assert taxi.duration_minutes == board_arrive - start == 30
    dep = out.start_time.hour * 60 + out.start_time.minute
    # 强约束班车前 15 分到乘车点
    assert dep - board_arrive == 15
    assert "打车前往" in taxi.name
    assert "前门大街北口" in taxi.name
    d2 = out.next_leg_detail or {}
    assert d2["taxi_km"] == 0.0 and d2["taxi_minutes"] == 0
    assert d2["taxi_cost"] == 0
    assert d2["service_minutes"] == d["service_minutes"]
    assert d2["departures"] == d["departures"]
    assert d2["depart_time"] == d["depart_time"]


def test_engine_outbound_detail_emits_multi_option_block(monkeypatch):
    """R20②（展示平权）：引擎去程卡 br 补齐 service_options 后，detail 必须
    走 _options_detail 多候选块——同站多种方式并排、推荐项平铺、全量进
    options。此前手工构造的 br 无 options 键，八达岭只出单一班次块。"""
    import app.services.access_services as access_services

    def _fake_options(city, name, **kwargs):
        assert name == "慕田峪长城"
        # board 锚必须是求解器选定的去程卡发车时刻 08:30
        assert kwargs["board_minutes"] == 8 * 60 + 30
        return [
            {
                "mode": "shuttle",
                "service_name": "前门旅游专线",
                "operator": "北京旅游集散中心",
                "boarding_stop": "前门大街北口",
                "boarding_lon": 116.3982,
                "boarding_lat": 39.8988,
                "depart": "08:30",
                "ride_minutes": 98,
                "last_mile_minutes": 8,
                "wait_minutes": 15,
                "recommended": True,
                "booking_url": "https://example.com/line1",
            },
            {
                # 2026-11-23 用户拍板「any bus should be replaced by taxi」后，
                # 公交不再进候选——这里用市郊铁路 S2 线验证多方式并排渲染。
                "mode": "train",
                "service_name": "市郊铁路S2线",
                "boarding_stop": "黄土店站",
                "boarding_lon": 116.392,
                "boarding_lat": 40.0,
                "depart": "08:45",
                "ride_minutes": 110,
                "last_mile_minutes": 10,
                "wait_minutes": 10,
            },
        ]

    monkeypatch.setattr(access_services, "service_options", _fake_options)
    items, out, mt, ret = _remote_day()
    plan = _plan(items)
    annotate_legs(plan)

    detail = out.next_leg_detail or {}
    opts = detail.get("options") or []
    assert len(opts) == 2, detail
    assert {o["service_name"] for o in opts} == {"前门旅游专线", "市郊铁路S2线"}
    # 推荐项（第一个）平铺为顶层字段，兼容旧读法
    assert detail["service_name"] == "前门旅游专线"
    assert detail["gateway"] == "前门大街北口"
    # options 块被 _options_detail 补全打车估算/购票链接
    assert all(
        "taxi_km" in o and "access_cost" in o and "booking_url" in o for o in opts
    )


def test_engine_outbound_detail_survives_service_options_failure(monkeypatch):
    """班次库异常时静默降级回单服务块，去程卡详情仍可用。"""
    import app.services.access_services as access_services

    def _boom(*args, **kwargs):
        raise RuntimeError("access_services down")

    monkeypatch.setattr(access_services, "service_options", _boom)
    items, out, mt, ret = _remote_day()
    plan = _plan(items)
    annotate_legs(plan)
    detail = out.next_leg_detail or {}
    assert detail.get("mode") == "access"
    assert not detail.get("options")


def test_taxi_card_idempotent():
    items, out, mt, ret = _remote_day()
    plan = _plan(items)
    annotate_legs(plan)
    attach_outbound_taxi_cards(plan)
    attach_outbound_taxi_cards(plan)
    taxis = [
        i
        for i in plan.days[0].items
        if str(i.item_id or "").startswith(TAXI_BOARD_PREFIX)
    ]
    assert len(taxis) == 1


def test_no_taxi_card_without_taxi_leg():
    # 乘车点=酒店脚下（km≈0）：无打车段不出卡
    items, out, mt, ret = _remote_day()
    plan = _plan(items)
    annotate_legs(plan)
    mt.access_boarding = None  # canonical 源置空：无打车段
    attach_outbound_taxi_cards(plan)
    left = [
        i
        for i in plan.days[0].items
        if str(i.item_id or "").startswith(TAXI_BOARD_PREFIX)
    ]
    assert not left


def test_taxi_minutes_profile_first_geo_fallback():
    from app.services.itinerary.rules import haversine_km, taxi_leg_min

    items, out, mt, ret = _remote_day()
    plan = _plan(items)
    annotate_legs(plan)
    attach_outbound_taxi_cards(plan)
    taxi = next(
        i
        for i in plan.days[0].items
        if str(i.item_id or "").startswith(TAXI_BOARD_PREFIX)
    )
    assert taxi.duration_minutes == 30  # 叫车15+车程15（档案车程优先）

    items2, out2, mt2, ret2 = _remote_day()
    mt2.access_taxi_minutes = None
    plan2 = _plan(items2)
    annotate_legs(plan2)
    attach_outbound_taxi_cards(plan2)
    taxi2 = next(
        i
        for i in plan2.days[0].items
        if str(i.item_id or "").startswith(TAXI_BOARD_PREFIX)
    )
    morning_pt = next(
        i
        for i in plan2.days[0].items
        if str(i.item_id or "").startswith("hotel-morning")
    ).location
    km = haversine_km(morning_pt, mt2.access_boarding)
    assert taxi2.duration_minutes == taxi_leg_min(km)
    assert taxi2.duration_minutes == (
        taxi2.end_time.hour * 60
        + taxi2.end_time.minute
        - (taxi2.start_time.hour * 60 + taxi2.start_time.minute)
    )


def test_response_copy_only_session_untouched():
    from app.api.plan import _plan_for_response

    items, out, mt, ret = _remote_day()
    plan = _plan(items)
    annotate_legs(plan)
    session_taxi_km = (out.next_leg_detail or {})["taxi_km"]
    resp = _plan_for_response(plan)
    rd = resp.days[0]
    taxis = [i for i in rd.items if str(i.item_id or "").startswith(TAXI_BOARD_PREFIX)]
    assert len(taxis) == 1
    ids = [i.item_id for i in rd.items]
    # 晨卡恒最前、打车卡紧随其后、然后去程卡
    assert ids.index("hotel-morning-d1") < ids.index("taxi-board-v1")
    assert ids.index("taxi-board-v1") < ids.index("access-out-v1")
    rout = next(i for i in rd.items if i.item_id == "access-out-v1")
    assert (rout.next_leg_detail or {})["taxi_km"] == 0.0
    # session 本体零打车卡 + taxi 字段保留
    assert not [
        i
        for i in plan.days[0].items
        if str(i.item_id or "").startswith(TAXI_BOARD_PREFIX)
    ]
    assert (out.next_leg_detail or {})["taxi_km"] == session_taxi_km


def test_taxi_card_unified_leg_fields_r56():
    """R56：打车卡带统一腿字段（距离/方式/分钟/费用/直线估算 + taxi_to 终点）——
    H5 用同一 legRowParts 渲染成「距乘车点 X km · 车程约 N 分 · ¥Y」，不再裸卡名。"""
    items, out, mt, ret = _remote_day()
    plan = _plan(items)
    annotate_legs(plan)
    attach_outbound_taxi_cards(plan)
    taxi = plan.days[0].items[1]
    assert taxi.next_leg_mode == "taxi"
    assert isinstance(taxi.distance_to_next_km, (int, float))
    assert (
        1.0 < taxi.distance_to_next_km < 3.0
    )  # 酒店(116.412,39.91)→乘车点(116.3982,39.8988)
    assert taxi.next_leg_minutes == 30  # 档案车程 15 + 叫车 15（R16 口径）
    assert isinstance(taxi.next_leg_cost_cny, (int, float))
    assert taxi.next_leg_cost_cny > 0
    assert taxi.leg_source == "estimate"
    assert isinstance(taxi.next_walk_minutes, int)
    assert taxi.next_walk_minutes >= 1
    dest = (taxi.next_leg_detail or {}).get("taxi_to") or {}
    assert dest.get("name") == mt.access_boarding_stop  # 乘车点名=档案 boarding_stop
    assert abs(dest["lon"] - mt.access_boarding.lon) < 1e-6
    assert abs(dest["lat"] - mt.access_boarding.lat) < 1e-6


def test_annotate_rerun_keeps_render_item_leg_fields_r57():
    """R57 根因回归（用户实报「乘车前往下一站」与「距下一站 X km」两种形式并存）。

    出站口 R41h-b 的 heal_free_meal_cards 在真填进餐厅后，会对**已挂好桥卡/
    打车卡的响应副本**再跑一遍全量 annotate_legs。桥卡/打车卡是
    VisitItem(category=transfer) 而非 TransferItem，清腿循环若照常清，
    leg_pairs 又不以它们成对——下发时距离/方式/分钟/费用全空，H5 只能回落
    裸卡名「🚕 乘车前往下一站·约 N 分钟」（线上 a3f0504a/f19b103f 实测 6~7 张）。
    合成渲染卡的腿字段自成本体，annotate 一律不动。
    """
    from app.services.trip_solver.assembly.bridges import attach_gap_bridges

    # 远郊日：打车卡（attach_outbound_taxi_cards 带统一腿字段 + taxi_to 终点）
    items, out, mt, ret = _remote_day()
    remote = _plan(items)
    annotate_legs(remote)
    attach_outbound_taxi_cards(remote)
    # 城内日：两张相邻景点之间的步行桥卡
    a = VisitItem(
        item_id="a",
        name="景山公园",
        category="historic",
        city="北京",
        day=1,
        location=GeoPoint(lon=116.397, lat=39.923),
        start_time=dtime(9, 0),
        end_time=dtime(10, 0),
        duration_minutes=60,
    )
    b = VisitItem(
        item_id="b",
        name="北海公园",
        category="historic",
        city="北京",
        day=1,
        location=GeoPoint(lon=116.39, lat=39.925),
        start_time=dtime(11, 0),
        end_time=dtime(12, 0),
        duration_minutes=60,
    )
    city = _plan([a, b])
    annotate_legs(city)
    attach_gap_bridges(city)

    def _taxi(plan):
        return next(
            i for i in plan.days[0].items if i.item_id.startswith("taxi-board-")
        )

    def _bridge(plan):
        return next(
            i for i in plan.days[0].items if i.item_id.startswith("leg-bridge-")
        )

    # 挂卡后字段齐备
    assert _taxi(remote).distance_to_next_km and _taxi(remote).next_leg_mode == "taxi"
    assert _bridge(city).distance_to_next_km is not None
    assert _bridge(city).next_leg_mode == "walk"
    # 模拟 heal_free_meal_cards 结尾那次全量 annotate（plan.py: notes 非空才跑）
    annotate_legs(remote)
    annotate_legs(city)
    taxi = _taxi(remote)
    assert taxi.distance_to_next_km and taxi.next_leg_mode == "taxi"
    assert (taxi.next_leg_detail or {}).get("taxi_to"), (
        "打车终点（乘车点）被 annotate 清掉"
    )
    bridge = _bridge(city)
    assert bridge.distance_to_next_km is not None, "桥卡距离被 annotate 清掉"
    assert bridge.next_leg_mode == "walk", "桥卡方式被 annotate 清掉"
    # 真卡照常被 annotate 重算（豁免只给合成渲染卡）
    assert a.distance_to_next_km is not None and a.next_leg_mode == "walk"
