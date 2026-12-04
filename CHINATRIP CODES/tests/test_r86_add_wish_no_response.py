# -*- coding: utf-8 -*-
"""R86（2026-12-03）「ADD 慕田峪长城」引擎无响应案·四道类级修复锁定。

生产实录（session ts-20261203225021285855）：用户发「ADD 慕田峪长城」，
① 闸门英文规则不认识 ADD → 落 Flash 分类器；② wish_fast 解析成功但
北京天数排满 → 静默交回 LLM 道；③ OpenCode 月度额度 429
（GoUsageLimitError，无 code/无限额/无绝对时间戳）不被识别为配额死 →
空重试后回复「模型暂时无响应，请再发一次」死循环；④ 失败回合仍整趟
实测腿+备选池扫描，单回合 93.6s，前端先超时=「引擎无响应」。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from datetime import time as _time

import httpx
import pytest

from app.services.agent.plan import PlanSession
from app.services.agent.wish_fast import (
    consume_fast_turn,
    try_fast_wish,
)
from app.services.gate import Lane, RequestGate
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)
from app.services.llm.base import ChatMessage
from app.services.llm.zhipu import LLMError, LLMQuotaError, ZhipuGLMAdapter
from app.services.trip_orchestrator.conversation import (
    ConversationMixin,
    _unplaced_wish_note,
)

# --- 1. 闸门规则：ADD/include 直进主车道（不花 Flash 调用） -----------------


class _NoFlash:
    async def chat(self, *args, **kwargs):  # pragma: no cover - 触发即失败
        raise AssertionError("rule hit must not call the flash classifier")


def _classify(text: str):
    gate = RequestGate(_NoFlash())
    return asyncio.run(gate.classify(text))


def test_gate_rule_add_verb_goes_main_lane():
    for text in (
        "ADD 慕田峪长城",
        "add 豫园",
        "Please add 故宫",
        "include 外滩",
        "I want to add 慕田峪长城",
    ):
        decision = _classify(text)
        assert decision.lane is Lane.main, text
        assert decision.intent == "attraction_visit", text
        assert decision.source == "rule", text


def test_gate_rule_visit_verbs_unchanged():
    decision = _classify("visit the Bund")
    assert decision.lane is Lane.main and decision.source == "rule"


# --- 2. zhipu 配额死识别：OpenCode GoUsageLimitError 形态 -------------------


def _adapter(handler, calls: list) -> ZhipuGLMAdapter:
    def counting(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    return ZhipuGLMAdapter(
        api_key="test",
        base_url="https://example.test",
        model="glm-test",
        timeout_seconds=2.0,
        transport=httpx.MockTransport(counting),
    )


def _go_quota_body() -> dict:
    # 2026-12-03 生产实录正文（截断）：无 code、无「限额」、无绝对时间戳
    return {
        "type": "error",
        "error": {
            "type": "GoUsageLimitError",
            "message": "OpenCode Go usage limit reached (monthly, resets in "
            "10d 12h). To keep going now, turn on Extra Usage at "
            "https://opencode.ai/console/wrk_0",
        },
    }


def test_opencode_usage_limit_fails_fast_as_quota():
    calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json=_go_quota_body())

    adapter = _adapter(handler, calls)
    with pytest.raises(LLMQuotaError) as exc_info:
        asyncio.run(adapter.chat([ChatMessage(role="user", content="hi")]))
    assert len(calls) == 1  # fail fast：一次 POST 即抛
    recover = datetime.strptime(exc_info.value.recover_at, "%Y-%m-%d %H:%M:%S")
    delta = recover - datetime.now()
    assert timedelta(days=10, hours=11) < delta < timedelta(days=10, hours=13)
    assert "http status 429" in str(exc_info.value)  # 视觉链子串兼容


def test_usage_limit_without_reset_time_still_quota():
    body = {
        "error": {
            "type": "GoUsageLimitError",
            "message": "OpenCode Go usage limit reached.",
        }
    }
    calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json=body)

    adapter = _adapter(handler, calls)
    with pytest.raises(LLMQuotaError) as exc_info:
        asyncio.run(adapter.chat([ChatMessage(role="user", content="hi")]))
    assert exc_info.value.recover_at is None
    assert len(calls) == 1


def test_plain_rate_limit_429_still_retries():
    body = {"error": {"code": "1113", "message": "余额不足或其他"}}
    calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json=body)

    adapter = _adapter(handler, calls)
    with pytest.raises(LLMError) as exc_info:
        asyncio.run(adapter.chat([ChatMessage(role="user", content="hi")]))
    assert not isinstance(exc_info.value, LLMQuotaError)
    assert len(calls) == 3  # 瞬态 429 维持 spaced retry


# --- 3. wish_fast diag：专名已解析但排不下 → 出参带确定性原因 ----------------

_BUND = GeoPoint(lon=121.4900, lat=31.2400)


def _visit(name: str, day: int, *, pinned: bool = False) -> VisitItem:
    return VisitItem(
        item_id=f"v-{name}",
        name=name,
        city="上海",
        day=day,
        duration_minutes=90,
        location=_BUND,
        category="sight",
        tier=8,
        pinned=pinned,
    )


class _StubAgent:
    def __init__(self, poi: dict | None) -> None:
        self._poi = poi
        self._item_seq = 0
        self._wish_bindings: dict[str, dict] = {}

    async def _poi_library_lookup(self, session, name, search_kw, city):
        # 城市闸测试需要「查得到行、但行自身城市不在行程城市内」：
        # 任何城市查询都返回同一行（行内 city=上海）。
        if self._poi:
            return dict(self._poi)
        return None

    async def _lookup_poi(self, name, city):  # pragma: no cover
        raise AssertionError("library hit must not hit the network")

    def alloc_item_id(self, plan=None, *, prefix="v"):
        self._item_seq += 1
        return f"{prefix}new{self._item_seq}"

    async def sync_wishes_to_trip_items(self, session, wishes, *, user_texts=None):
        return [], []

    def _sync_wish_rows(self, session):
        return None

    def _sync_planned_rows(self, session):
        return None


def _packed_plan() -> ItineraryPlan:
    # 单日、全天被钉卡占满：240min 心愿卡无任何落位/让位空间
    blocker = VisitItem(
        item_id="v-钉死",
        name="钉死大卡",
        city="上海",
        day=1,
        duration_minutes=13 * 60,
        location=_BUND,
        category="sight",
        tier=1,
        pinned=True,
        start_time=_time(8, 0),
        end_time=_time(21, 0),
    )
    return ItineraryPlan(
        itinerary_id="it-r86",
        cities=["上海"],
        days=[DayPlan(day=1, base_city="上海", items=[blocker])],
    )


def _mutianyu_poi() -> dict:
    return {
        "source_poi_id": "ct_上海_8",
        "name": "豫园",
        "city": "上海",
        "category": "park",
        "location": [_BUND.lon, _BUND.lat],
        "suggested_duration_min": 240,
    }


def test_try_fast_wish_unplaced_fills_diag():
    session = PlanSession(
        session_id="s-r86-diag",
        device_id="d-r86",
        cities=["上海"],
        days=1,
        state="ready",
    )
    session.plan = _packed_plan()
    agent = _StubAgent(_mutianyu_poi())
    diag: dict = {}
    out = asyncio.run(try_fast_wish(agent, session, "add 豫园", diag=diag))
    assert out is None  # 排不下 → 交主车道
    assert diag.get("unplaced", {}).get("name") == "豫园"
    assert diag["unplaced"].get("city") == "上海"
    assert diag["unplaced"].get("duration_min") == 240


def test_try_fast_wish_off_trip_fills_diag():
    session = PlanSession(
        session_id="s-r86-offtrip",
        device_id="d-r86",
        cities=["北京"],
        days=2,
        state="ready",
    )
    session.plan = ItineraryPlan(
        itinerary_id="it-r86b",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=[_visit("故宫", 1)])],
    )
    agent = _StubAgent(_mutianyu_poi())  # poi 城市=上海，不在行程城市内
    diag: dict = {}
    out = asyncio.run(try_fast_wish(agent, session, "add 豫园", diag=diag))
    assert out is None
    assert diag.get("unplaced", {}).get("off_trip") is True


# --- 4. 失败回合：配额死 fail-fast + 诚实附言 + 零变化回合标记 ----------------


class _QuotaLLM:
    def __init__(self) -> None:
        self.calls = 0

    async def chat(self, *args, **kwargs):
        self.calls += 1
        raise LLMQuotaError("zhipu http status 429 (quota exhausted)", recover_at=None)


class _FakeAgent(ConversationMixin):
    def __init__(self) -> None:
        self._llm = _QuotaLLM()

    def _type_ask_hit(self, session, text):
        return False

    def _edit_system_prompt(self, session):
        return ""


def test_quota_failure_reply_is_honest_and_fast():
    plan = _packed_plan()
    session = PlanSession(
        session_id="s-r86-quota",
        device_id="d-r86",
        cities=["上海"],
        days=1,
        state="ready",
    )
    session.plan = plan
    agent = _FakeAgent()
    # 快路径排不下（diag 出参）→ LLM 道配额死：附言给确定性原因
    reply_holder = {}

    async def run():
        # 先走 try_fast_wish 拿 diag（与 _apply_conversation 内部一致）
        return await agent._apply_conversation(session, "add 豫园")

    # 豫园不在 _FakeAgent 的库里（无 _poi_library_lookup）——直接验证
    # LLM 失败分支本身：quota fail-fast（1 次调用）+ 零变化回合标记。
    out = asyncio.run(run())
    _session, reply, change = out
    assert change is None
    assert agent._llm.calls == 1  # 配额死不再第二次尝试
    assert "额度" in reply or "quota" in reply.lower()
    assert consume_fast_turn("s-r86-quota") is True  # 端点跳过实测腿/备选池
    reply_holder["reply"] = reply


def test_unplaced_wish_note_wording():
    note = _unplaced_wish_note(
        {"unplaced": {"name": "慕田峪长城", "city": "北京", "duration_min": 240}}
    )
    assert "慕田峪长城" in note and "北京" in note and "4" in note
    note_off = _unplaced_wish_note(
        {"unplaced": {"name": "豫园", "city": "上海", "off_trip": True}}
    )
    assert "豫园" in note_off and "上海" in note_off
    assert _unplaced_wish_note({}) == ""
    assert _unplaced_wish_note(None) == ""
