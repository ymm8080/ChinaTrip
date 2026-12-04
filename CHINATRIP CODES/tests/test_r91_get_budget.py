# -*- coding: utf-8 -*-
"""R91（2026-12-04）读闸墙钟预算：GET 首开不许被实测链挂死。

现场：10 天会话部署后首开 GET 很慢——24 对腿 × amap 单次超时 + 逐城 top200
补点池扫描 + 班次表回填串成一条长链，冷缓存探针 120s/420s 双超时。
规则：预算内能测多少测多少；超时即停发新的实测/库扫，腿保留直线估算并
披露「下次打开继续实测」，补点留到下次打开。GET 必须有限时间返回。

锁三件事：
1. 预算耗尽 → 一条 amap 实测请求都不发（不空转）；
2. 预算耗尽 → 逐城 top200 池扫描不发（DB 最重段）；
3. 预算充足 → 照常实测，并撤掉上次遗留的「按直线估算」陈旧披露。
"""

import asyncio
from datetime import time

from app.services.agent.plan import PlanningAgent, PlanSession
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)


def run(coro):
    return asyncio.run(coro)


class _LegStub:
    """walking_route + driving_route 双端点桩，记录调用次数。"""

    vendor = "stub"

    def __init__(self):
        self.walk_calls = []
        self.drive_calls = []

    async def walking_route(
        self, origin, destination, *, origin_id=None, destination_id=None
    ):
        self.walk_calls.append((origin, destination))
        return {"distance_m": 1200, "duration_s": 900}

    async def driving_route(
        self, origin, destination, *, origin_id=None, destination_id=None
    ):
        self.drive_calls.append((origin, destination))
        return {"distance_m": 9000, "duration_s": 1200}


class _PoolSpy:
    """poi_details 鸭子类型：只记 top_pois_in_city 调用数。"""

    def __init__(self):
        self.top_calls = []

    def top_pois_in_city(self, city, limit):
        self.top_calls.append((city, limit))
        return []

    def get(self, source_poi_id):
        return None

    def get_by_name(self, city, name):
        return None


def _session(*, assumptions=None):
    a = VisitItem(
        item_id="v-a",
        name="外滩",
        city="上海",
        day=1,
        start_time=time(9, 0),
        end_time=time(10, 0),
        location=GeoPoint(lon=121.4903, lat=31.2397),
    )
    b = VisitItem(
        item_id="v-b",
        name="豫园",
        city="上海",
        day=1,
        start_time=time(10, 30),
        end_time=time(11, 30),
        location=GeoPoint(lon=121.4921, lat=31.2270),
    )
    plan = ItineraryPlan(
        itinerary_id="it-r91",
        cities=["上海"],
        days=[DayPlan(day=1, base_city="上海", items=[a, b])],
        assumptions=list(assumptions or []),
    )
    return PlanSession(
        session_id="ts-r91",
        device_id="d-r91",
        cities=["上海"],
        days=1,
        state="ready",
        plan=plan,
    )


def test_budget_exhausted_skips_all_amap_leg_calls_and_discloses():
    """预算已是过去时 → 一条实测都不发，腿留直线估算并披露。"""
    stub = _LegStub()
    agent = PlanningAgent(None, amap_client=stub, auto_restaurants=False)
    session = _session()
    # deadline=0.0 一定在 monotonic() 之前 → 预算已耗尽
    run(agent.refresh_legs(session, deadline=0.0))
    assert stub.walk_calls == [], "预算耗尽不得再发步行实测"
    assert stub.drive_calls == [], "预算耗尽不得再发驾车实测"
    assert any("直线估算" in str(n) for n in session.plan.assumptions), (
        "腿没实测必须披露，不能静默当实测"
    )


def test_budget_available_measures_legs_and_clears_stale_note():
    """预算充足 → 照常实测，且撤掉上次遗留的「按直线估算」披露。"""
    stub = _LegStub()
    agent = PlanningAgent(None, amap_client=stub, auto_restaurants=False)
    stale = "本次打开为控制等待时长，3 条车程/步行腿按直线估算，下次打开继续实测"
    session = _session(assumptions=[stale])
    run(agent.refresh_legs(session, deadline=10**12))
    assert stub.walk_calls or stub.drive_calls, "预算充足应正常发实测"
    assert not any("下次打开继续实测" in str(n) for n in session.plan.assumptions), (
        "实测跑完后旧的预算披露必须撤掉，别留陈旧噪音"
    )


def test_budget_exhausted_skips_library_pool_scan():
    """预算耗尽 → 逐城 top200 补点池扫描不发（DB 最重段）。"""
    spy = _PoolSpy()
    agent = PlanningAgent(None, amap_client=None, poi_details=spy)
    session = _session()
    run(agent._fill_leftover_time(session.plan, deadline=0.0))
    assert spy.top_calls == [], "预算耗尽不得再扫库池"


def test_budget_available_runs_library_pool_scan():
    """预算充足 → 逐城池扫描照常跑（对照，防止守卫过度）。"""
    spy = _PoolSpy()
    agent = PlanningAgent(None, amap_client=None, poi_details=spy)
    session = _session()
    run(agent._fill_leftover_time(session.plan, deadline=10**12))
    assert spy.top_calls, "预算充足应扫库池"
