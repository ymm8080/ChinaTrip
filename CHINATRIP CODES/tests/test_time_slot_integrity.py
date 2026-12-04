# -*- coding: utf-8 -*-
"""Time-slot integrity: transfer-day untimed blind spot, deterministic
reconcile, degraded-solver fallback sequencing, and plan persistence.

Regression scope: user-reported "day 3 in Xiamen + 9am flight to
Chongqing" — an untimed departure-city visit on a transfer day used to
pass validation silently, and the plan never reached the itinerary
store (phantom itinerary_id, empty H5 行程 tab).
"""

import json
from datetime import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth import router as auth_router
from app.api.itineraries import (
    get_account_service,
    get_entitlement_service,
    get_store,
)
from app.api.itineraries import router as itineraries_router
from app.api.plan import get_plan_sessions, get_planning_agent
from app.api.plan import router as plan_router
from app.config import Settings, get_settings
from app.services.accounts import AccountService
from app.services.agent.plan import (
    PlanningAgent,
    PlanSessionStore,
    _fallback_sequence_times,
    _reconcile_transfer_days,
)
from app.services.entitlement import EntitlementService, InMemoryQuotaStore
from app.services.itinerary import (
    DayPlan,
    ItineraryPlan,
    TransferItem,
    VisitItem,
    validate_plan,
)
from app.services.itinerary_store import InMemoryItineraryStore
from app.services.llm.base import ChatResult
from app.services.state_persist import SqliteStateBackend

DEVICE_HEADERS = {"X-Device-ID": "device-tsi"}


def _visit(item_id, name, city, day, duration=90, start=None, pinned=False):
    end = None
    if start is not None:
        end = time(
            (start.hour * 60 + start.minute + duration) // 60 % 24,
            (start.hour * 60 + start.minute + duration) % 60,
        )
    return VisitItem(
        item_id=item_id,
        name=name,
        city=city,
        day=day,
        duration_minutes=duration,
        start_time=start,
        end_time=end,
        pinned=pinned,
    )


def _transfer(item_id, day, seq, frm, to, start, end):
    dur = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    return TransferItem(
        item_id=item_id,
        day=day,
        seq=seq,
        from_city=frm,
        to_city=to,
        mode="flight",
        start_time=start,
        end_time=end,
        duration_minutes=dur,
    )


def _xiamen_chongqing_plan():
    """Day 3: 9am XMN->CKG flight plus a stranded untimed Xiamen visit."""
    return ItineraryPlan(
        itinerary_id="it-tsi-1",
        cities=["厦门", "重庆"],
        days=[
            DayPlan(
                day=1,
                base_city="厦门",
                items=[
                    _visit("v1", "鼓浪屿", "厦门", 1, 120, time(9, 0)),
                ],
            ),
            DayPlan(
                day=2,
                base_city="厦门",
                items=[
                    _visit("v2", "南普陀寺", "厦门", 2, 90, time(9, 0)),
                ],
            ),
            DayPlan(
                day=3,
                base_city="厦门",
                items=[
                    _visit("v3", "曾厝垵", "厦门", 3, 90),  # untimed + wrong city
                    _transfer("t1", 3, 1, "厦门", "重庆", time(9, 0), time(12, 0)),
                    _visit("v4", "洪崖洞", "重庆", 3, 120),  # untimed arrival visit
                ],
            ),
            DayPlan(
                day=4,
                base_city="重庆",
                items=[
                    _visit("v5", "磁器口", "重庆", 4, 120, time(10, 0)),
                ],
            ),
        ],
    )


# --- rules: untimed visit on a transfer day is a hard error ---------------


def test_untimed_visit_on_transfer_day_is_error():
    plan = _xiamen_chongqing_plan()
    report = validate_plan(plan, poi_hours=[])
    untimed_errors = [
        v
        for v in report.violations
        if v.severity == "error" and "没有起止时间" in v.message
    ]
    assert untimed_errors, "untimed transfer-day visit must hard-fail"
    assert any("曾厝垵" in v.message for v in untimed_errors)


def test_timed_transfer_day_visits_pass_buffer_check():
    plan = _xiamen_chongqing_plan()
    for day in plan.days:
        for item in day.items:
            if isinstance(item, VisitItem) and item.start_time is None:
                day.items.remove(item)
    report = validate_plan(plan, poi_hours=[])
    assert not [v for v in report.violations if "没有起止时间" in v.message]


# --- reconcile: stranded departure-city visits move off the transfer day --


def test_reconcile_moves_stranded_visit_to_earlier_same_city_day():
    plan = _xiamen_chongqing_plan()
    notes = _reconcile_transfer_days(plan)
    day3 = plan.days[2]
    assert all(not (isinstance(i, VisitItem) and i.city == "厦门") for i in day3.items)
    moved = next(i for i in plan.days[1].items if i.item_id == "v3")
    assert moved.day == 2
    assert moved.start_time is not None
    assert any("曾厝垵" in n for n in notes)


def test_reconcile_drops_visit_when_no_earlier_same_city_day():
    plan = _xiamen_chongqing_plan()
    plan.days = plan.days[2:]  # no 厦门-base day before the flight day
    notes = _reconcile_transfer_days(plan)
    day3 = plan.days[0]
    assert all(not (isinstance(i, VisitItem) and i.city == "厦门") for i in day3.items)
    assert any("移除" in n for n in notes)


def test_reconcile_keeps_pinned_visits():
    plan = _xiamen_chongqing_plan()
    for day in plan.days:
        for item in day.items:
            if item.item_id == "v3":
                item.pinned = True
    notes = _reconcile_transfer_days(plan)
    day3 = plan.days[2]
    assert any(i.item_id == "v3" for i in day3.items)  # untouched
    assert notes == []


# --- fallback sequencing: solver degradation never ships 未排 -------------


def test_fallback_sequences_untimed_visits_around_transfer():
    plan = _xiamen_chongqing_plan()
    _reconcile_transfer_days(plan)
    _fallback_sequence_times(plan)
    for day in plan.days:
        for item in day.items:
            assert item.start_time is not None, f"{item.item_id} left untimed"
    # Arrival-city visit on the flight day must start after landing + buffer.
    hongyadong = next(i for d in plan.days for i in d.items if i.item_id == "v4")
    start_min = hongyadong.start_time.hour * 60 + hongyadong.start_time.minute
    assert start_min >= 12 * 60 + 90  # 12:00 landing + 90min iron-rule-4 buffer
    report = validate_plan(plan, poi_hours=[])
    assert report.ok, [v.message for v in report.violations]


# --- persistence: 行程只在显式 save 时落库（2026-10-20 产品规则） ----------


V0_JSON = json.dumps(
    {
        "items": [
            {
                "name": "外滩",
                "city": "上海",
                "category": "sight",
                "day": 1,
                "duration_minutes": 90,
            },
            {
                "name": "西湖",
                "city": "杭州",
                "category": "sight",
                "day": 2,
                "duration_minutes": 120,
            },
        ],
        "assumptions": [],
    },
    ensure_ascii=False,
)


class StubAdapter:
    name = "stub"

    def __init__(self, replies):
        self.replies = list(replies)

    async def chat(self, messages, *, temperature=0.3, max_tokens=None):
        assert self.replies, "scripted replies exhausted"
        return ChatResult(content=self.replies.pop(0), model="stub")


def make_app(agent):
    app = FastAPI()
    sessions = PlanSessionStore()
    itineraries = InMemoryItineraryStore()
    app.dependency_overrides[get_settings] = lambda: Settings(llm_backend="mock")
    app.dependency_overrides[get_planning_agent] = lambda: agent
    app.dependency_overrides[get_plan_sessions] = lambda: sessions
    app.dependency_overrides[get_store] = lambda: itineraries
    app.dependency_overrides[get_entitlement_service] = lambda: EntitlementService(
        InMemoryQuotaStore(), rules=[]
    )
    # 保存需登录（2026-10-29）：save 用例走真注册/登录链路；单实例（lambda
    # 每请求新建会丢会话）。
    _accounts = AccountService(SqliteStateBackend(":memory:"), itineraries)
    app.dependency_overrides[get_account_service] = lambda: _accounts
    app.include_router(plan_router)
    app.include_router(itineraries_router)
    app.include_router(auth_router)
    return app


def auth_headers(client: TestClient, username: str = "tester") -> dict:
    """注册即登录：带 Bearer token 的设备头（保存必须登录，2026-10-29）。"""
    resp = client.post(
        "/api/v1/auth/register",
        json={"username": username, "password": "secret6"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    return {**DEVICE_HEADERS, "Authorization": f"Bearer {resp.json()['token']}"}


def test_plan_start_does_not_autopersist_and_save_persists():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = TestClient(make_app(agent))
    resp = client.post(
        "/api/v1/plan/start",
        json={
            "cities": ["上海", "杭州"],
            "days": 2,
            "preferences": "地标美食",
            "start_date": "2026-11-25",
        },
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    sid = resp.json()["session_id"]
    iid = resp.json()["plan"]["itinerary_id"]

    # No auto-mirror: the working copy is invisible to /itineraries.
    assert (
        client.get(f"/api/v1/itineraries/{iid}", headers=DEVICE_HEADERS).status_code
        == 404
    )
    listed = client.get("/api/v1/itineraries", headers=DEVICE_HEADERS)
    assert listed.json() == []

    # Explicit save creates the record + first snapshot.
    saved = client.post(
        f"/api/v1/plan/{sid}/save", json={}, headers=auth_headers(client)
    )
    assert saved.status_code == 201
    meta = saved.json()
    assert meta["sync_version"] == 1
    assert "plan" not in meta
    got = client.get(f"/api/v1/itineraries/{iid}", headers=DEVICE_HEADERS)
    assert got.status_code == 200
    listed = client.get("/api/v1/itineraries", headers=DEVICE_HEADERS)
    assert iid in [r["itinerary_id"] for r in listed.json()]


def test_plan_message_then_save_freezes_latest_plan(monkeypatch):
    # R26/R29：显式钉死服务路径（R29 起缺省=CP-SAT，pin 仍保持确定性）
    # TRIP_SOLVER=cpsat，编辑回合就走 800ms 引擎信封，负载下变成
    # 「重排中」延后——同一份测试在两种环境里语义漂移。引擎面由
    # plan_api 的缝测试覆盖，这里要的是确定性。
    monkeypatch.setenv("TRIP_SOLVER", "legacy")
    edit_json = json.dumps(
        {
            "reply": "ok",
            "diffs": [{"op": "move", "item_id": "v1", "new_day": 2}],
            "need_clarification": [],
        },
        ensure_ascii=False,
    )
    # R25/R26: the edit turn may resample a degenerate/unparseable draw
    # (LLM_ATTEMPTS=2) and the product may legitimately defer an edit
    # (「重排中，稍后自动更新」); the user's recovery is "send again". Give the
    # stub fuel for retries and resend like a user would, then verify the
    # edit LANDED before saving — this test is about save freezing the
    # latest plan, not about edit latency.
    agent = PlanningAgent(StubAdapter([V0_JSON] + [edit_json] * 8))
    client = TestClient(make_app(agent))
    # Single-city session: under the 2026-10-19 origin rule the two-city
    # variant would drop 外滩 (origin) and strand 西湖 on the return-train
    # day, leaving no v1 to move. Here v1=外滩 exists and the move lands.
    start = client.post(
        "/api/v1/plan/start",
        json={
            "cities": ["上海"],
            "days": 2,
            "preferences": "地标美食",
            "start_date": "2026-11-25",
        },
        headers=DEVICE_HEADERS,
    )
    sid = start.json()["session_id"]
    iid = start.json()["plan"]["itinerary_id"]
    landed = None
    last_reply = ""
    for _attempt in range(3):
        msg = client.post(
            f"/api/v1/plan/{sid}/message",
            json={"text": "把外滩挪到第二天"},
            headers=DEVICE_HEADERS,
        )
        assert msg.status_code == 200
        last_reply = str(msg.json().get("reply") or "")
        days = {
            it["item_id"]: it["day"]
            for d in msg.json()["plan"]["days"]
            for it in d["items"]
        }
        landed = days.get("v1")
        if landed == 2:
            break
    assert landed == 2, (landed, last_reply)
    # Still nothing in the store until the user clicks save.
    assert (
        client.get(f"/api/v1/itineraries/{iid}", headers=DEVICE_HEADERS).status_code
        == 404
    )

    hdrs = auth_headers(client)
    saved = client.post(f"/api/v1/plan/{sid}/save", json={}, headers=hdrs)
    assert saved.status_code == 201
    got = client.get(f"/api/v1/itineraries/{iid}", headers=DEVICE_HEADERS)
    assert got.status_code == 200
    body = got.json()
    assert body["working_sync_version"] == 1
    items = [i for d in body["plan"]["days"] for i in d["items"]]
    moved = next(i for i in items if i["item_id"] == "v1")
    # frozen copy holds the latest plan (diagnostics: when this goes red the
    # reply says which path degraded -- LLM retry exhausted vs apply miss)
    assert moved["day"] == 2, (moved, msg.json().get("reply"))
    assert body["snapshots"]  # one immutable snapshot frozen

    # Second save: upsert bumps the working copy, freezes another snapshot.
    second = client.post(f"/api/v1/plan/{sid}/save", json={}, headers=hdrs)
    assert second.status_code == 201
    assert second.json()["sync_version"] == 2
