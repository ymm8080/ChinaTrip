# -*- coding: utf-8 -*-
"""2026-12-05 生成期墙钟预算（用户令「GENERATE PLANNING 超过 2 分钟，improve」）。

现场：legacy 生成回合无界跑 _enrich_parallel——高德限流/超时下 15-24 对腿 +
逐点营业时间回源串行，生产日志实测 123-139s，/sites/confirm 首版生成因此
被拖到 2 分钟。规则：生成/编辑回合的实测补链只许在预算内跑，到点即停发新
批次，未测腿保留直线估算并披露；城际班次回填同理（12306 冷缓存/多源超时）。

锁三件事：
1. _enrich_parallel 在预算到点时快速返回，绝不等满 stub 的 5s 网络延时；
2. _enrich_hours 的营业时间链同样受预算约束（此前是最慢的一段）；
3. fill_structural_leg_numbers 的逐腿查表受 deadline 约束并披露未回填。
"""

import asyncio
from datetime import time
from time import monotonic

from app.services.agent.plan import PlanningAgent, PlanSession
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    TransferItem,
    VisitItem,
)
from app.services.trip_solver.leg_numbers import fill_structural_leg_numbers


def run(coro):
    return asyncio.run(coro)


class _SlowRouteStub:
    """route/hours 双族桩：每次调用睡 5s，模拟高德限流/超时。"""

    vendor = "stub"

    def __init__(self):
        self.walk_calls = 0
        self.search_hours_calls = 0

    async def walking_route(
        self, origin, destination, *, origin_id=None, destination_id=None
    ):
        self.walk_calls += 1
        await asyncio.sleep(5)
        return {"distance_m": 1200, "duration_s": 900}

    async def driving_route(
        self, origin, destination, *, origin_id=None, destination_id=None
    ):
        await asyncio.sleep(5)
        return {"distance_m": 9000, "duration_s": 1200}

    async def place_hours(self, poi_id):
        await asyncio.sleep(5)
        return None

    async def search_hours(self, name, city):
        self.search_hours_calls += 1
        await asyncio.sleep(5)
        return None


class _EmptyDetails:
    """poi_details 鸭子类型：全部 miss，保持 items 在回源链上。"""

    def get(self, poi_id):
        return None

    def get_by_name(self, city, name):
        return None

    def upsert(self, *args, **kwargs):
        return None


class _SlowTrains:
    async def search(self, from_city, to_city, date):
        await asyncio.sleep(5)
        return []


def _session():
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
        itinerary_id="it-gen-budget",
        cities=["上海"],
        days=[DayPlan(day=1, base_city="上海", items=[a, b])],
    )
    return PlanSession(
        session_id="ts-gen-budget",
        device_id="d-gen-budget",
        cities=["上海"],
        days=1,
        state="ready",
        plan=plan,
    )


def test_enrich_parallel_stops_at_budget():
    stub = _SlowRouteStub()
    agent = PlanningAgent(None, amap_client=stub, auto_restaurants=False)
    session = _session()

    started = monotonic()
    run(agent._enrich_parallel(session.plan, budget_seconds=0.2))
    elapsed = monotonic() - started

    assert elapsed < 2.0, f"预算 0.2s 却跑了 {elapsed:.1f}s，实测链没有被预算截断"
    assert stub.walk_calls >= 1, "预算开始时应该已发首批实测"
    assert any("直线估算" in str(n) for n in session.plan.assumptions), (
        "预算截断的腿必须披露为直线估算，不能静默当实测"
    )


def test_enrich_hours_stops_at_budget():
    stub = _SlowRouteStub()
    agent = PlanningAgent(
        None,
        amap_client=stub,
        poi_details=_EmptyDetails(),
        auto_restaurants=False,
    )
    session = _session()

    started = monotonic()
    run(agent._enrich_hours(session.plan, deadline=monotonic() + 0.2))
    elapsed = monotonic() - started

    assert elapsed < 2.0, f"营业时间链预算 0.2s 却跑了 {elapsed:.1f}s"
    assert stub.search_hours_calls >= 1, "预算开始时应该已发首批回源"


class _SlowSearchChain:
    vendor = "stub"

    def __init__(self):
        self.calls = 0

    async def search_poi(self, keywords, *, city=None):
        self.calls += 1
        await asyncio.sleep(5)
        return []


def test_collect_candidates_stops_at_deadline():
    chain = _SlowSearchChain()
    agent = PlanningAgent(None, search_chain=[chain], auto_restaurants=False)

    started = monotonic()
    candidates, assumptions = run(
        agent._collect_candidates(
            ["上海"],
            ["外滩"],
            deadline=monotonic() + 0.2,
        )
    )
    elapsed = monotonic() - started

    assert elapsed < 2.0, f"候选检索预算 0.2s 却跑了 {elapsed:.1f}s"
    assert chain.calls >= 1, "预算开始时应该已发首批检索"
    assert any("候选检索" in str(n) for n in assumptions), (
        "预算截断必须披露未完成的候选检索"
    )


def test_location_backfill_stops_at_deadline():
    chain = _SlowSearchChain()
    agent = PlanningAgent(
        None,
        amap_client=_SlowRouteStub(),
        search_chain=[chain],
        auto_restaurants=False,
    )
    plan = ItineraryPlan(
        itinerary_id="it-loc-budget",
        cities=["上海"],
        days=[
            DayPlan(
                day=1,
                base_city="上海",
                items=[
                    VisitItem(
                        item_id="v-noloc",
                        name="外滩",
                        city="上海",
                        day=1,
                        start_time=time(9, 0),
                        end_time=time(10, 0),
                        location=None,
                    )
                ],
            )
        ],
    )

    started = monotonic()
    run(agent._backfill_locations(plan, deadline=monotonic() + 0.2))
    elapsed = monotonic() - started

    assert elapsed < 2.0, f"坐标回填预算 0.2s 却跑了 {elapsed:.1f}s"
    assert plan.days[0].items[0].location is None, "预算截断不得伪造坐标"


def test_fill_structural_leg_numbers_stops_at_deadline():
    xfer = TransferItem(
        item_id="xfer-1",
        day=1,
        seq=1,
        from_city="上海",
        to_city="北京",
        mode="train",
        start_time=time(9, 0),
        end_time=time(12, 0),
        duration_minutes=180,
    )
    plan = ItineraryPlan(
        itinerary_id="it-leg-budget",
        cities=["上海", "北京"],
        days=[DayPlan(day=1, base_city="上海", items=[xfer])],
    )

    started = monotonic()
    notes = run(
        fill_structural_leg_numbers(
            plan,
            start_date="2026-12-07",
            trains=_SlowTrains(),
            flights=None,
            deadline=monotonic() + 0.2,
        )
    )
    elapsed = monotonic() - started

    assert elapsed < 2.0, f"班次回填预算 0.2s 却跑了 {elapsed:.1f}s"
    assert not xfer.train_no, "预算截断的腿不得凭空造号"
    assert any("未回填" in str(n) for n in notes), (
        "预算截断必须披露未回填的班次，不能静默交付占位卡"
    )
