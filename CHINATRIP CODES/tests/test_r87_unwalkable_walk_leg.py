# -*- coding: utf-8 -*-
"""R87（2026-12-04 用户实报「上海中心大厦 步行 1.2公里 19分钟 到黄浦江 IT IS WRONG」）：

病根：annotate 按直线 km ≤ TAXI_WALK_MAX_KM 选 walk（上海中心大厦→黄浦江游览
金陵东路码头直线 1.16km——中间隔着黄浦江，步行实测要绕 8.22km/110min）；
高德实测回来后 apply_measured/_replay_measured_legs 只写距离字段、从不重判
模式——「步行 1.2公里 19分钟」的跨江腿永远挂在盘面上。

修（类级）：实测步行里程超出步行域（>TAXI_WALK_MAX_KM）即改判打车——
enrich 实测当场改判并补驾车实测（R58 链），replay 缓存回放同步改判，
分钟/费用走打车估算/实测口径；步行可达的实测腿与 access 接驳腿零影响。
"""

import asyncio
from datetime import time

import pytest

from app.services.agent.plan import PlanningAgent
from app.services.itinerary.fares import estimate_taxi_fare
from app.services.itinerary.legs import annotate_legs
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem
from app.services.itinerary.rules import (
    TAXI_HAIL_MINUTES,
    TAXI_WALK_MAX_KM,
    taxi_leg_min,
    travel_gap_needed,
)

TOWER = (121.505327, 31.233555)  # 上海中心大厦（存量会话 v26 实测坐标）
PIER = (121.493218, 31.232488)  # 黄浦江游览（金陵东路码头）v27——直线 1.16km 隔江
WALK_ROUTE = {
    "distance_m": 8220,
    "duration_s": 6600,
}  # 高德步行实测：绕桥 8.22km/110min
DRIVE_ROUTE = {"distance_m": 5400, "duration_s": 1080}  # 驾车实测：隧道 5.4km/18min


class RiverStub:
    """跨江对双端点桩：步行端点回 8.22km/110min，驾车端点回 5.4km/18min。"""

    vendor = "amap"

    def __init__(self):
        self.walk_calls = []
        self.drive_calls = []

    async def walking_route(
        self, origin, destination, *, origin_id=None, destination_id=None
    ):
        self.walk_calls.append((origin, destination))
        return dict(WALK_ROUTE)

    async def driving_route(
        self, origin, destination, *, origin_id=None, destination_id=None
    ):
        self.drive_calls.append((origin, destination))
        return dict(DRIVE_ROUTE)


class NearStub(RiverStub):
    """步行可达对照桩：实测 1.1km/14min（真实可步行）。"""

    async def walking_route(
        self, origin, destination, *, origin_id=None, destination_id=None
    ):
        self.walk_calls.append((origin, destination))
        return {"distance_m": 1100, "duration_s": 840}


def _item(item_id, name, lon, lat, start, end, dur):
    return VisitItem(
        item_id=item_id,
        name=name,
        category="attraction",
        city="上海",
        location=GeoPoint(lon=lon, lat=lat),
        day=1,
        duration_minutes=dur,
        start_time=start,
        end_time=end,
    )


def _plan():
    return ItineraryPlan(
        itinerary_id="x",
        cities=["上海"],
        days=[
            DayPlan(
                day=1,
                base_city="上海",
                items=[
                    _item("v26", "上海中心大厦", *TOWER, time(15, 9), time(16, 19), 70),
                    _item(
                        "v27",
                        "黄浦江游览（金陵东路码头）",
                        *PIER,
                        time(16, 52),
                        time(18, 21),
                        89,
                    ),
                ],
            )
        ],
        assumptions=[],
    )


def _agent(stub):
    return PlanningAgent(None, amap_client=stub, auto_restaurants=False)


def _leg_key():
    return (
        f"{TOWER[0]:.6f},{TOWER[1]:.6f}",
        f"{PIER[0]:.6f},{PIER[1]:.6f}",
    )


def test_annotate_picks_walk_across_river_precondition():
    """病根复现：直线 1.16km ≤ 1.5 → annotate 选 walk（约 19 分钟）。"""
    plan = _plan()
    annotate_legs(plan)
    a = plan.days[0].items[0]
    assert a.next_leg_mode == "walk"
    assert a.distance_to_next_km == pytest.approx(1.16, abs=0.05)
    assert a.next_leg_minutes == 19  # 用户实报的「19分钟」
    assert a.leg_source == "estimate"


def test_enrich_flips_unwalkable_measured_walk_to_taxi():
    """实测步行 8.22km（超步行域）→ 当场改判打车并补驾车实测。"""
    plan = _plan()
    annotate_legs(plan)
    stub = RiverStub()
    asyncio.run(_agent(stub)._enrich_legs(plan))
    a = plan.days[0].items[0]
    assert a.next_leg_mode == "taxi"
    assert a.distance_to_next_km == pytest.approx(5.4, abs=0.01)
    assert a.next_leg_minutes == round(1080 / 60) + TAXI_HAIL_MINUTES
    assert a.next_leg_cost_cny == estimate_taxi_fare("上海", 5.4)
    assert a.leg_source == "amap"
    # 改判后走了驾车端点实测（不是只把步行数字摆着）
    assert stub.drive_calls


def test_enrich_first_pass_without_drive_fn_still_flips():
    """老桩无 driving_route：改判仍发生（打车估算口径），不留跨江步行。"""

    class WalkOnly(RiverStub):
        driving_route = None  # 老桩形态：无驾车端点

    plan = _plan()
    annotate_legs(plan)
    stub = WalkOnly()
    asyncio.run(_agent(stub)._enrich_legs(plan))
    a = plan.days[0].items[0]
    assert a.next_leg_mode == "taxi"
    assert a.distance_to_next_km == pytest.approx(8.22, abs=0.01)
    _need = travel_gap_needed(a, plan.days[0].items[1])
    assert a.next_leg_minutes == (
        int(_need) if _need is not None else taxi_leg_min(8.22)
    )
    assert a.next_leg_cost_cny == estimate_taxi_fare("上海", 8.22)


def test_replay_flips_unwalkable_cached_walk_to_taxi():
    """零网络回放：缓存里的实测步行 8.22km 同样改判打车（估算口径）。"""
    plan = _plan()
    annotate_legs(plan)
    agent = _agent(RiverStub())
    agent._leg_cache[_leg_key()] = (8.22, 110)
    agent._replay_measured_legs(plan)
    a = plan.days[0].items[0]
    assert a.next_leg_mode == "taxi"
    assert a.distance_to_next_km == pytest.approx(8.22, abs=0.01)
    # annotate 打车分支同口径：travel_gap_needed 优先（本对=30 分钟地板）
    _need = travel_gap_needed(a, plan.days[0].items[1])
    assert a.next_leg_minutes == (
        int(_need) if _need is not None else taxi_leg_min(8.22)
    )
    assert a.next_leg_cost_cny == estimate_taxi_fare("上海", 8.22)
    assert a.leg_source == "amap"


def test_replay_drive_cache_overrides_estimate_after_flip():
    """改判后驾车实测缓存接管：分钟/费用按实测里程，不再停估算。"""
    plan = _plan()
    annotate_legs(plan)
    agent = _agent(RiverStub())
    agent._leg_cache[_leg_key()] = (8.22, 110)
    agent._leg_drive_cache[_leg_key()] = (5.4, 18 + TAXI_HAIL_MINUTES)
    agent._replay_measured_legs(plan)
    a = plan.days[0].items[0]
    assert a.next_leg_mode == "taxi"
    assert a.distance_to_next_km == pytest.approx(5.4, abs=0.01)
    assert a.next_leg_minutes == 18 + TAXI_HAIL_MINUTES
    assert a.next_leg_cost_cny == estimate_taxi_fare("上海", 5.4)


def test_walkable_measured_walk_untouched():
    """对照：实测 1.1km 真实可步行 → 维持 walk，既有行为零变化。"""
    plan = _plan()
    annotate_legs(plan)
    stub = NearStub()
    asyncio.run(_agent(stub)._enrich_legs(plan))
    a = plan.days[0].items[0]
    assert a.next_leg_mode == "walk"
    assert a.distance_to_next_km == pytest.approx(1.1, abs=0.01)
    assert a.next_walk_minutes == 14
    assert a.leg_source == "amap"
    assert not stub.drive_calls  # 可达步行不烧驾车端点


def test_access_leg_never_flipped():
    """接驳腿（access）不受改判影响——有班次专线口径不动。"""
    plan = _plan()
    annotate_legs(plan)
    a = plan.days[0].items[0]
    a.next_leg_mode = "access"  # 模拟接驳链已挂
    agent = _agent(RiverStub())
    agent._leg_cache[_leg_key()] = (8.22, 110)
    agent._replay_measured_legs(plan)
    assert a.next_leg_mode == "access"


def test_threshold_boundary():
    """阈值同源：恰在 TAXI_WALK_MAX_KM 内的实测仍步行，超出才改判。"""
    plan = _plan()
    annotate_legs(plan)
    agent = _agent(RiverStub())
    agent._leg_cache[_leg_key()] = (TAXI_WALK_MAX_KM, 22)
    agent._replay_measured_legs(plan)
    assert plan.days[0].items[0].next_leg_mode == "walk"
