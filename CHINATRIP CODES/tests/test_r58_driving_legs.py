# -*- coding: utf-8 -*-
"""R58（2026-11-29）：打车腿与纯打车回城明细的驾车路线实测。

用户实报「DAY1 FROM HOTEL TO 迪斯尼 20公里 车程约 37 分钟（含叫车） · 约
¥57，20公里车程时间和预估金额都不准」——三个数全是直线估算：
km=haversine(城心锚,迪士尼)=20.18、分钟=round(20.18×1.3/70×60)+15=37、
费用=tariff(上海, 20.18)=57。修=打车腿（next_leg_mode=taxi）与纯打车
回城明细（direction=return & mode=taxi）改走 driving_route 实测：
分钟=实测车程+叫车缓冲、费用按实测里程重估城市价目表；步行腿/接驳腿
口径不动；无 driving_route 的老桩回落步行端点（兼容）。
"""

import asyncio
from datetime import time

import httpx
import pytest

from app.api.plan import _measured_leg_snapshot, _restore_measured_legs
from app.services.agent.plan import PlanningAgent
from app.services.amap_client import AmapClient
from app.services.baidu_client import BaiduClient
from app.services.itinerary.fares import TAXI_DETOUR_FACTOR, estimate_taxi_fare
from app.services.itinerary.legs import annotate_legs
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem
from app.services.itinerary.rules import TAXI_HAIL_MINUTES, taxi_leg_min

CITY_ANCHOR = (121.4737, 31.2304)  # 上海城心（酒店晨卡锚点，存量会话实值）
DISNEY = (121.6603, 31.1440)  # 上海迪士尼乐园（存量会话实值）


class DriveStub:
    """walking_route + driving_route 双端点桩。"""

    vendor = "stubvendor"

    def __init__(self, walk=None, drive=None):
        self.walk = walk or {"distance_m": 1100, "duration_s": 900}
        self.drive = drive or {"distance_m": 29560, "duration_s": 2400}
        self.walk_calls = []
        self.drive_calls = []

    async def walking_route(
        self, origin, destination, *, origin_id=None, destination_id=None
    ):
        self.walk_calls.append((origin, destination))
        return dict(self.walk)

    async def driving_route(
        self, origin, destination, *, origin_id=None, destination_id=None
    ):
        self.drive_calls.append((origin, destination))
        return dict(self.drive)


class WalkOnlyStub:
    """老桩形状：只有步行端点（打车腿应回落步行端点=既有行为）。"""

    vendor = "walkstub"

    def __init__(self, walk=None):
        self.walk = walk or {"distance_m": 29560, "duration_s": 2400}
        self.walk_calls = []

    async def walking_route(
        self, origin, destination, *, origin_id=None, destination_id=None
    ):
        self.walk_calls.append((origin, destination))
        return dict(self.walk)


def _morning():
    return VisitItem(
        item_id="hotel-morning-d1",
        name="🏨 从酒店出发（今日起点）",
        category="hotel",
        city="上海",
        day=1,
        duration_minutes=10,
        location=None,
        anchor_location=GeoPoint(lon=CITY_ANCHOR[0], lat=CITY_ANCHOR[1]),
        start_time=time(8, 30),
        end_time=time(8, 40),
    )


def _disney():
    return VisitItem(
        item_id="v1",
        name="上海迪士尼乐园",
        category="theme_park",
        city="上海",
        day=1,
        duration_minutes=390,
        location=GeoPoint(lon=DISNEY[0], lat=DISNEY[1]),
        start_time=time(9, 30),
        end_time=time(16, 0),
    )


def _night():
    return VisitItem(
        item_id="hotel-night-d1",
        name="🏨 回酒店·夜间休息",
        category="hotel",
        city="上海",
        day=1,
        duration_minutes=60,
        start_time=time(22, 0),
        end_time=time(23, 0),
    )


def _plan():
    return ItineraryPlan(
        itinerary_id="x",
        cities=["上海"],
        days=[
            DayPlan(day=1, base_city="上海", items=[_morning(), _disney(), _night()])
        ],
        assumptions=[],
    )


def _agent(stub):
    return PlanningAgent(None, amap_client=stub, auto_restaurants=False)


def test_bug_reproduction_estimate_shape():
    """病根复现（2026-12-04 用户令改判）：酒店未验证时晨卡腿不再按城心锚
    报 20.18km/37 分假精度——改挂「最多约 1 小时」上限腿；回城明细口径不变。
    """
    plan = _plan()
    annotate_legs(plan)
    a = plan.days[0].items[0]
    assert a.next_leg_mode == "taxi"
    assert a.next_leg_hotel_missing is True
    assert a.distance_to_next_km is None  # 公里数宁缺毋假
    assert a.next_leg_minutes == 60
    assert a.next_leg_cost_cny is None
    assert a.leg_source == "estimate"
    b = plan.days[0].items[1]
    assert b.next_leg_detail["direction"] == "return"
    assert b.next_leg_detail["mode"] == "taxi"
    assert b.next_leg_detail["taxi_minutes"] == taxi_leg_min(20.18)


def test_taxi_pair_measured_by_driving_route():
    """打车腿改走驾车端点：距离/分钟/费用一体实测，不再烧步行调用。

    2026-12-04 用户令：酒店缺失上限腿（晨卡）不实测——起点是未知酒店，
    测出来的只是城心假起点；回城明细照旧实测。
    """
    plan = _plan()
    annotate_legs(plan)
    stub = DriveStub()
    asyncio.run(_agent(stub)._enrich_legs(plan))
    # 只有回城明细一次驾车实测；晨卡上限腿跳过；步行端点零调用
    assert len(stub.drive_calls) == 1
    assert not stub.walk_calls
    a = plan.days[0].items[0]
    assert a.next_leg_hotel_missing is True
    assert a.distance_to_next_km is None
    assert a.next_leg_minutes == 60
    assert a.leg_source == "estimate"


def test_taxi_return_detail_measured():
    """纯打车回城明细同批实测：数值键与投影字段一体自愈，信号键不动。"""
    plan = _plan()
    annotate_legs(plan)
    b = plan.days[0].items[1]
    before = dict(b.next_leg_detail)
    stub = DriveStub()
    asyncio.run(_agent(stub)._enrich_legs(plan))
    d = b.next_leg_detail
    assert d["taxi_km"] == pytest.approx(29.56, abs=0.01)
    assert d["taxi_minutes"] == round(2400 / 60) + TAXI_HAIL_MINUTES
    assert d["service_minutes"] == d["taxi_minutes"]
    assert d["taxi_cost"] == estimate_taxi_fare("上海", 29.56)
    # 信号键原样（R49/R50 口径）
    assert d["direction"] == before["direction"] == "return"
    assert d["to_city"] == before["to_city"]
    assert d["next_stop"] == before["next_stop"]
    assert d["depart_time"] == before["depart_time"]
    assert d["service_name"] is None
    # arrive_time 跟实测分钟重算（16:00 散场 + 55 分）
    assert d["arrive_time"] != before["arrive_time"]
    # 投影字段与明细一致
    assert b.next_leg_minutes == d["taxi_minutes"]
    assert b.next_leg_cost_cny == d["taxi_cost"]
    assert b.leg_source == "stubvendor"


def test_replay_restores_measured_taxi_fields():
    """annotate 重排把字段重置回直线估算后，缓存零网络回放打车实测。

    2026-12-04 用户令：晨卡上限腿不参与实测/回灌（假起点）；回城明细照旧。
    """
    plan = _plan()
    annotate_legs(plan)
    stub = DriveStub()
    agent = _agent(stub)
    asyncio.run(agent._enrich_legs(plan))
    annotate_legs(plan)  # 重排：字段回到估算口径
    a = plan.days[0].items[0]
    assert a.next_leg_hotel_missing is True
    assert a.next_leg_minutes == 60  # 上限腿保持口径，不回灌实测
    agent._replay_measured_legs(plan)
    assert a.next_leg_minutes == 60
    assert a.next_leg_hotel_missing is True
    b = plan.days[0].items[1]
    assert b.next_leg_detail["taxi_minutes"] == round(2400 / 60) + TAXI_HAIL_MINUTES
    assert b.next_leg_minutes == b.next_leg_detail["taxi_minutes"]
    # 驾车实测里程进了步行缓存（回城明细同批写入，打车矩阵取距离口径）
    assert agent._leg_cache[("121.660300,31.144000", "121.473700,31.230400")][
        0
    ] == pytest.approx(29.56, abs=0.01)


def test_taxi_pair_falls_back_to_walking_stub():
    """无 driving_route 的老桩：打车腿回落步行端点（既有行为兼容）。

    2026-12-04 用户令：晨卡上限腿不实测（假起点）——无 driving_route 的
    老桩也不再拿步行端点去测它；本用例改用「非酒店缺失」的打车对验证回落。
    """
    va = VisitItem(
        item_id="vA",
        name="人民广场",
        category="sight",
        city="上海",
        day=1,
        duration_minutes=120,
        location=GeoPoint(lon=121.4737, lat=31.2304),
        start_time=time(9, 0),
        end_time=time(11, 0),
    )
    plan = ItineraryPlan(
        itinerary_id="x",
        cities=["上海"],
        days=[DayPlan(day=1, base_city="上海", items=[va, _disney(), _night()])],
        assumptions=[],
    )
    annotate_legs(plan)
    stub = WalkOnlyStub()
    asyncio.run(_agent(stub)._enrich_legs(plan))
    assert stub.walk_calls
    a = plan.days[0].items[0]
    assert a.leg_source == "walkstub"
    assert a.distance_to_next_km == pytest.approx(29.56, abs=0.01)
    # 步行端点只测距离——分钟仍是直线估算口径（存量矛盾行的成因，正是
    # driving_route 存在的意义；老桩兼容 = 不回退既有行为）
    assert a.next_leg_minutes == taxi_leg_min(20.18)


def test_walk_pair_still_uses_walking_endpoint():
    """≤1.5km 步行档腿仍走步行端点，不吃驾车实测。"""
    va = VisitItem(
        item_id="vA",
        name="豫园",
        category="sight",
        city="上海",
        day=1,
        duration_minutes=120,
        location=GeoPoint(lon=121.4737, lat=31.2304),
        start_time=time(9, 0),
        end_time=time(11, 0),
    )
    vb = VisitItem(
        item_id="vB",
        name="外滩",
        category="sight",
        city="上海",
        day=1,
        duration_minutes=60,
        location=GeoPoint(lon=121.4837, lat=31.2296),
        start_time=time(12, 0),
        end_time=time(13, 0),
    )
    plan = ItineraryPlan(
        itinerary_id="x",
        cities=["上海"],
        days=[DayPlan(day=1, base_city="上海", items=[va, vb])],
        assumptions=[],
    )
    annotate_legs(plan)
    a = plan.days[0].items[0]
    assert a.next_leg_mode == "walk"
    stub = DriveStub()
    asyncio.run(_agent(stub)._enrich_legs(plan))
    assert stub.walk_calls and not stub.drive_calls


def test_amap_driving_route_parses_v3_payload():
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "status": "1",
                "info": "OK",
                "infocode": "10000",
                "route": {
                    "paths": [{"distance": "29560", "duration": "2400", "steps": []}]
                },
            },
        )

    client = AmapClient(
        key="test-key",
        base_url="https://restapi.amap.test/v3",
        transport=httpx.MockTransport(handler),
    )
    result = asyncio.run(client.driving_route("121.4737,31.2304", "121.6603,31.1440"))
    assert result["distance_m"] == 29560
    assert result["duration_s"] == 2400
    params = captured[0].url.params
    assert params["origin"] == "121.4737,31.2304"
    assert params["key"] == "test-key"
    # v3 driving 不带 *_id（v5 才有）
    assert "origin_id" not in params
    assert "destination_id" not in params


def test_baidu_driving_route_swaps_and_parses():
    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "status": 0,
                "result": {"routes": [{"distance": 29560, "duration": 2400}]},
            },
        )

    client = BaiduClient(
        ak="test-ak",
        base_url="https://api.map.baidu.test",
        transport=httpx.MockTransport(handler),
    )
    result = asyncio.run(client.driving_route("121.4737,31.2304", "121.6603,31.1440"))
    assert result["distance_m"] == 29560
    assert result["duration_s"] == 2400
    # 高德序 'lon,lat'（GCJ-02）→ 百度序 'lat,lng'
    assert captured[0].url.params["origin"].startswith("31.23")
    assert captured[0].url.params["ak"] == "test-ak"


def test_measured_leg_snapshot_restore_roundtrip():
    """audit 门全量重算不得打回实测：坐标对没变=原值回灌。

    2026-12-04 用户令：酒店缺失上限腿不参与快照/回灌——改用非酒店打车对
    （人民广场 → 迪士尼）验证同一条 roundtrip 语义。
    """
    va = VisitItem(
        item_id="vA",
        name="人民广场",
        category="sight",
        city="上海",
        day=1,
        duration_minutes=120,
        location=GeoPoint(lon=121.4737, lat=31.2304),
        start_time=time(9, 0),
        end_time=time(11, 0),
    )
    plan = ItineraryPlan(
        itinerary_id="x",
        cities=["上海"],
        days=[DayPlan(day=1, base_city="上海", items=[va, _disney(), _night()])],
        assumptions=[],
    )
    annotate_legs(plan)
    a = plan.days[0].items[0]
    # 手工置为「实测」形状（模拟 enrich 的驾车回写）
    a.distance_to_next_km = 34.48
    a.next_leg_minutes = 65
    a.next_leg_cost_cny = 93
    a.leg_source = "baidu"
    snap = _measured_leg_snapshot(plan)
    assert snap, "measured leg must be snapshotted"
    annotate_legs(plan)  # 全量重算 → 打回直线估算
    assert a.leg_source == "estimate"
    assert a.next_leg_minutes == taxi_leg_min(20.18)
    n = _restore_measured_legs(plan, snap)
    assert n >= 1
    assert a.leg_source == "baidu"
    assert a.distance_to_next_km == pytest.approx(34.48, abs=0.01)
    assert a.next_leg_minutes == 65
    assert a.next_leg_cost_cny == 93


def test_measured_restore_skips_hotel_missing_cap_leg():
    """酒店缺失上限腿不得被实测快照回灌顶掉（2026-12-04 用户令）。"""
    plan = _plan()
    annotate_legs(plan)
    a = plan.days[0].items[0]
    assert a.next_leg_hotel_missing is True
    snap = _measured_leg_snapshot(plan) or {}
    annotate_legs(plan)
    _restore_measured_legs(plan, snap)
    assert a.next_leg_hotel_missing is True
    assert a.next_leg_minutes == 60
    assert a.distance_to_next_km is None


def test_measured_restore_skips_changed_topology():
    """终点坐标变了（填充换锚）的腿保留重算值，不把 A 对端实测错挂 B 对端。"""
    plan = _plan()
    annotate_legs(plan)
    a = plan.days[0].items[0]
    b = plan.days[0].items[1]
    a.leg_source = "baidu"
    a.distance_to_next_km = 34.48
    a.next_leg_minutes = 65
    a.next_leg_cost_cny = 93
    snap = _measured_leg_snapshot(plan)
    # 模拟填充换锚：迪士尼坐标挪位（拓扑变化）
    b.location = GeoPoint(lon=121.25, lat=31.05)
    annotate_legs(plan)
    assert a.leg_source == "estimate"
    n = _restore_measured_legs(plan, snap)
    assert a.leg_source == "estimate"
    assert n == 0
