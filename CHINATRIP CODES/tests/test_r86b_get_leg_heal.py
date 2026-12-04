# -*- coding: utf-8 -*-
"""R86b: GET /plan/{id} 读闸幂等班次回填（受损盘刷新自愈）。

R86 补的是「编辑缝不再丢班次」，但已经被打坏的存量盘（生产会话
ts-20261203225021285855：10 天 北京/成都/重庆/上海）不会自己好——它的
xfer-* 结构腿停在 08:30 占位、无班次号/车站，assumptions 里却还留着开局
缝的旧「自动选定 MU1001/G2445」行。GET 是 H5 刷新/重开页面的唯一恢复口，
所以自愈必须挂在这里。

钉死四条口径：
1. 无号 xfer 腿刷新即回填真实班次（与四条引擎缝同一个 helper）；
2. 用户已填班次绝不被覆盖（铁律19 用户权威），且此时走零 IO 快路径；
3. 盘里没有待补腿时，读路径一次时刻表都不查（零 IO）；
4. 回填查不到/抛异常不拦读：占位卡照常下发，下回刷新再试。
"""

from __future__ import annotations

import inspect
from datetime import time as dtime

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.itineraries import (
    _account_from_auth,
    get_entitlement_service,
    get_itinerary_service,
    get_store,
)
from app.api.itineraries import router as itineraries_router
from app.api.plan import get_plan_session, get_plan_sessions, get_planning_agent
from app.api.plan import router as plan_router
from app.config import Settings, get_settings
from app.services.agent.plan import PlanningAgent, PlanSession, PlanSessionStore
from app.services.entitlement import EntitlementService, InMemoryQuotaStore
from app.services.itinerary import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    TransferItem,
    VisitItem,
)
from app.services.itinerary_store import InMemoryItineraryStore, ItineraryService

DEVICE_HEADERS = {"X-Device-ID": "device-1"}


class _StubLLM:
    name = "stub"

    async def chat(self, messages, *, temperature=0.3, max_tokens=None):
        raise AssertionError("LLM not expected in R86b read-gate tests")


def _sight(item_id: str, name: str, day: int, city: str) -> VisitItem:
    return VisitItem(
        item_id=item_id,
        name=name,
        category="sight",
        city=city,
        day=day,
        start_time=dtime(9, 0),
        end_time=dtime(12, 0),
        duration_minutes=180,
        location=GeoPoint(lon=116.40, lat=39.90),
    )


def _damaged_plan(with_user_number: bool = False) -> ItineraryPlan:
    """受损盘还原：xfer-* 结构腿只有 08:30 占位、无班次号/车站。"""
    xfer = TransferItem(
        item_id="xfer-d2",
        day=2,
        seq=0,
        from_city="北京",
        to_city="上海",
        mode="train",
        start_time=dtime(8, 30),
        end_time=dtime(10, 30),
        duration_minutes=120,
        train_no="G99" if with_user_number else None,
    )
    return ItineraryPlan(
        itinerary_id="it-r86b",
        cities=["北京", "上海"],
        start_date="2026-12-07",
        days=[
            DayPlan(day=1, base_city="北京", items=[_sight("v1", "故宫", 1, "北京")]),
            DayPlan(
                day=2,
                base_city="上海",
                items=[xfer, _sight("v2", "外滩", 2, "上海")],
            ),
        ],
    )


def _clean_plan() -> ItineraryPlan:
    """干净盘：没有结构腿可补（快路径用例）。"""
    return ItineraryPlan(
        itinerary_id="it-r86b-clean",
        cities=["北京"],
        start_date="2026-12-07",
        days=[
            DayPlan(day=1, base_city="北京", items=[_sight("v1", "故宫", 1, "北京")])
        ],
    )


def _harness(plan: ItineraryPlan):
    app = FastAPI()
    store = PlanSessionStore()
    itins = InMemoryItineraryStore()
    entitlement = EntitlementService(InMemoryQuotaStore(), rules=[])
    app.dependency_overrides[get_settings] = lambda: Settings(llm_backend="mock")
    app.dependency_overrides[get_planning_agent] = lambda: PlanningAgent(_StubLLM())
    app.dependency_overrides[get_plan_sessions] = lambda: store
    app.dependency_overrides[get_store] = lambda: itins
    app.dependency_overrides[get_entitlement_service] = lambda: entitlement
    app.dependency_overrides[get_itinerary_service] = lambda: ItineraryService(itins)
    app.dependency_overrides[_account_from_auth] = lambda: None
    app.include_router(plan_router)
    app.include_router(itineraries_router)
    session = PlanSession(
        session_id="s-r86b",
        device_id="device-1",
        cities=list(plan.cities),
        days=len(plan.days),
        state="ready",
        plan=plan,
        assumptions=[],
        history=[],
        start_date="2026-12-07",
    )
    store.save(session)
    return TestClient(app), store, session.session_id


def _xfer(plan: ItineraryPlan) -> TransferItem:
    return next(it for d in plan.days for it in d.items if isinstance(it, TransferItem))


def test_get_heals_unfilled_structural_leg_and_persists():
    """刷新即自愈：无号 xfer 腿补出真实班次，且落库（不止响应层）。"""
    client, store, sid = _harness(_damaged_plan())
    resp = client.get(f"/api/v1/plan/{sid}", headers=DEVICE_HEADERS)
    assert resp.status_code == 200

    saved = store.get(sid, device_id="device-1")
    xfer = _xfer(saved.plan)
    # 腿窗 (08:00,12:00) 内最早班 = G3 09:00（R84b 窗口语义）
    assert xfer.train_no == "G3"
    assert (xfer.start_time, xfer.end_time) == (dtime(9, 0), dtime(13, 36))
    assert any("自动选定" in a and "G3" in a for a in saved.plan.assumptions)
    # 响应体也必须带上补好的号（卡面口径）
    body = resp.json()
    leg = next(
        i
        for d in body["plan"]["days"]
        for i in d["items"]
        if i.get("item_id") == "xfer-d2"
    )
    assert leg.get("train_no") == "G3"


def test_get_respects_user_filled_number_and_skips_io(monkeypatch):
    """用户已填班次：不覆盖、不改时刻、也不查时刻表（零 IO 快路径）。"""
    from app.services.trip_solver import leg_numbers as _ln

    calls: list[int] = []

    async def _spy(*a, **k):
        calls.append(1)
        return []

    monkeypatch.setattr(_ln, "fill_structural_leg_numbers", _spy)
    client, store, sid = _harness(_damaged_plan(with_user_number=True))
    resp = client.get(f"/api/v1/plan/{sid}", headers=DEVICE_HEADERS)
    assert resp.status_code == 200

    saved = store.get(sid, device_id="device-1")
    xfer = _xfer(saved.plan)
    assert xfer.train_no == "G99"
    assert (xfer.start_time, xfer.end_time) == (dtime(8, 30), dtime(10, 30))
    assert calls == []
    assert not any("自动选定" in a for a in saved.plan.assumptions)


def test_get_fast_path_queries_no_timetable_when_nothing_to_fill(monkeypatch):
    """盘里没有待补结构腿 → 一次时刻表都不查。"""
    from app.services.trip_solver import leg_numbers as _ln

    calls: list[int] = []

    async def _spy(*a, **k):
        calls.append(1)
        return []

    monkeypatch.setattr(_ln, "fill_structural_leg_numbers", _spy)
    client, _store, sid = _harness(_clean_plan())
    resp = client.get(f"/api/v1/plan/{sid}", headers=DEVICE_HEADERS)
    assert resp.status_code == 200
    assert calls == []


def test_get_heal_failure_still_serves_placeholder(monkeypatch):
    """回填抛异常不拦读：200 照常，占位卡原样，不造号。"""
    from app.services.trip_solver import leg_numbers as _ln

    async def _boom(*a, **k):
        raise RuntimeError("timetable down")

    monkeypatch.setattr(_ln, "fill_structural_leg_numbers", _boom)
    client, store, sid = _harness(_damaged_plan())
    resp = client.get(f"/api/v1/plan/{sid}", headers=DEVICE_HEADERS)
    assert resp.status_code == 200
    xfer = _xfer(store.get(sid, device_id="device-1").plan)
    assert xfer.train_no is None
    assert (xfer.start_time, xfer.end_time) == (dtime(8, 30), dtime(10, 30))


def test_get_heal_is_idempotent_across_refreshes():
    """幂等：第二次刷新不再命中（不重复披露、不重复查表）。"""
    client, store, sid = _harness(_damaged_plan())
    for _ in range(2):
        resp = client.get(f"/api/v1/plan/{sid}", headers=DEVICE_HEADERS)
        assert resp.status_code == 200
    saved = store.get(sid, device_id="device-1")
    assert _xfer(saved.plan).train_no == "G3"
    assert sum(1 for a in saved.plan.assumptions if "自动选定" in a) == 1


def test_get_route_source_gate():
    """源码门：GET 读闸必须挂回填（防回归成「只有编辑缝修了、存量盘不救」）。"""
    src = inspect.getsource(get_plan_session)
    assert "fill_structural_leg_numbers" in src
    assert "_has_unfilled_structural_legs" in src
