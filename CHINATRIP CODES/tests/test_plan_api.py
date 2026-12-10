"""Plan API tests: /api/v1/plan/start + /plan/{id}/message.

App assembly mirrors tests/test_translate_api.py: stub adapters, fresh
PlanSessionStore per app, dependency overrides only.
"""

import json
import os
from datetime import datetime, time, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.amap import get_search_chain
from app.api.itineraries import (
    _account_from_auth,
    get_entitlement_service,
    get_store,
)
from app.api.itineraries import router as itineraries_router
from app.api.plan import (
    get_fast_lane,
    get_plan_sessions,
    get_planning_agent,
    get_request_gate,
    get_task_store,
)
from app.api.plan import router as plan_router
from app.config import Settings, get_settings
from app.middleware.lang import LangMiddleware
from app.services.agent.plan import (
    PlanningAgent,
    PlanSession,
    PlanSessionStore,
    _normalize_city,
    _parse_cities,
)
from app.services.entitlement import EntitlementService, InMemoryQuotaStore
from app.services.gate import RequestGate
from app.services.itinerary import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    TransferItem,
    VisitItem,
)
from app.services.itinerary_store import InMemoryItineraryStore
from app.services.llm.base import ChatResult
from app.services.llm.zhipu import LLMError
from app.services.poi_details import PoiDetailStore

DEVICE_HEADERS = {"X-Device-ID": "device-1"}

V0_JSON = json.dumps(
    {
        "items": [
            # 75' 轻点（2026-11-04 大点闸：>80min 最晚 15:30 开场，day1
            # 13:14 抵 +150 地板=15:44 起排装不下 120' 大点→会被丢弃）——
            # V0 保住 day1 落点位，供 pin/move/replace 机制用例引用。
            {
                "name": "西湖",
                "city": "杭州",
                "category": "sight",
                "day": 1,
                "duration_minutes": 75,
            },
            {
                "name": "雷峰塔",
                "city": "杭州",
                "category": "sight",
                "day": 2,
                "duration_minutes": 60,
            },
        ],
        "assumptions": [],
    },
    ensure_ascii=False,
)

EDIT_JSON = json.dumps(
    {
        "reply": "已把雷峰塔挪到第三天",
        "diffs": [{"op": "move", "item_id": "v2", "new_day": 3}],
        "need_clarification": [],
    },
    ensure_ascii=False,
)


class StubAdapter:
    name = "stub"

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)

    async def chat(self, messages, *, temperature=0.3, max_tokens=None):
        assert self.replies, "scripted replies exhausted"
        return ChatResult(content=self.replies.pop(0), model="stub")


class ExplodingAdapter:
    name = "explode"

    async def chat(self, messages, *, temperature=0.3, max_tokens=None):
        raise LLMError("backend down")


def make_app(agent: PlanningAgent) -> FastAPI:
    app = FastAPI()
    store = PlanSessionStore()  # one store per app, like the prod singleton
    itineraries = InMemoryItineraryStore()
    entitlement = EntitlementService(InMemoryQuotaStore(), rules=[])
    app.dependency_overrides[get_settings] = lambda: Settings(llm_backend="mock")
    app.dependency_overrides[get_planning_agent] = lambda: agent
    app.dependency_overrides[get_plan_sessions] = lambda: store
    app.dependency_overrides[get_store] = lambda: itineraries
    app.dependency_overrides[get_entitlement_service] = lambda: entitlement
    # §6.12 双车道依赖（2026-10-27）：不 override 会在全套联跑时命中
    # 进程级单例（真实 zhipu 适配器/真任务库）——消息用例必须确定性离线。
    app.dependency_overrides[get_request_gate] = lambda: RequestGate(
        ExplodingAdapter()
    )  # Flash 不可用 → escalate → main，与旧行为一致
    from app.services.fast_lane import FastLane

    app.dependency_overrides[get_fast_lane] = lambda: FastLane(
        poi_details=_NoopPoi(),
        trip_items=_NoopTrip(),
        translate=_NoopTranslate(),
    )
    from app.services.task_queue import TaskStore

    _task_store = TaskStore(":memory:")
    app.dependency_overrides[get_task_store] = lambda: _task_store
    app.include_router(plan_router)
    app.include_router(itineraries_router)
    return app


class _NoopPoi:
    def get_by_name(self, city, name):
        return None

    def search_keyword(self, city, tokens, *, limit=5):
        return []


class _NoopTrip:
    def list_groups(self, itinerary_id=None):
        return {"wishlist": []}


class _NoopTranslate:
    async def translate(self, text, *, source_lang, target_lang):
        raise AssertionError("translate fast lane not expected in plan_api tests")


def client_for(agent: PlanningAgent) -> TestClient:
    return TestClient(make_app(agent))


def start(client: TestClient, body: dict, headers=None):
    # R18（2026-11-22 拍板「date is mandatory field」）：出发日期必填后，
    # 生成类用例统一带日期；纯偏好/文字闸用例（无 cities/days）不带，
    # 保持原有 intake/clarify 形态。要测「无日期必弹卡」的用例请直发
    # client.post（见 test_start_form_without_date_returns_intake）。
    body = dict(body)
    if (body.get("cities") or body.get("days")) and "start_date" not in body:
        body["start_date"] = "2026-11-25"
    return client.post(
        "/api/v1/plan/start", json=body, headers=headers or DEVICE_HEADERS
    )


def _session(client: TestClient, agent: PlanningAgent, sid: str):
    """取会话本体（看规划期只写会话态、没写库）。"""
    store = client.app.dependency_overrides[get_plan_sessions]()
    return store.get(sid, device_id=DEVICE_HEADERS["X-Device-ID"])


def message(client: TestClient, session_id: str, text: str, headers=None):
    return client.post(
        f"/api/v1/plan/{session_id}/message",
        json={"text": text},
        headers=headers or DEVICE_HEADERS,
    )


# --- POST /plan/start ------------------------------------------------------


def test_start_200_ready_with_plan_assumptions_and_violations():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    resp = start(
        client_for(agent),
        {"cities": ["上海", "杭州"], "days": 3, "preferences": "喜欢走路"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    assert body["session_id"]
    assert len(body["plan"]["days"]) == 3
    assert any("节奏" in a for a in body["assumptions"])
    assert isinstance(body["violations"], list)
    modes = [
        i.get("mode") for d in body["plan"]["days"] for i in d["items"] if "mode" in i
    ]
    # 开放行程（结束城市杭州=终点）只有去程段；去程优先飞机（2026-11-04 拍板）
    assert modes == ["flight"]


def test_start_intercity_mode_stored_and_invalid_rejected():
    """2026-11-07 拍板：起始页交通选择落会话（全程城际段统一口径，后续
    重排路径经 session.intercity_mode 自动沿用）；非法值被 Literal 契约挡 422。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    store = app.dependency_overrides[get_plan_sessions]()
    client = TestClient(app)
    resp = client.post(
        "/api/v1/plan/start",
        json={
            "cities": ["上海", "杭州"],
            "days": 3,
            "preferences": "喜欢走路",
            "intercity_mode": "train",
            "start_date": "2026-11-25",
        },
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    sid = resp.json()["session_id"]
    assert store.get(sid, device_id="device-1").intercity_mode == "train"
    bad = client.post(
        "/api/v1/plan/start",
        json={"cities": ["上海", "杭州"], "days": 3, "intercity_mode": "ship"},
        headers=DEVICE_HEADERS,
    )
    assert bad.status_code == 422


def test_start_200_clarify_when_info_missing():
    agent = PlanningAgent(StubAdapter([]))  # no LLM call expected
    resp = start(client_for(agent), {})
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "clarify"
    assert body["clarify"]
    assert "plan" not in body


def test_start_200_clarify_asks_preference_when_info_complete():
    agent = PlanningAgent(StubAdapter([]))  # no LLM call expected
    resp = start(client_for(agent), {"cities": ["上海"], "days": 2})
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "clarify"
    assert any(
        ("偏好" in q or "观光" in q) and "无特别要求" in q for q in body["clarify"]
    )
    assert "plan" not in body


def test_start_missing_device_id_returns_400():
    agent = PlanningAgent([])
    resp = client_for(agent).post(
        "/api/v1/plan/start", json={"cities": ["北京"], "days": 1}
    )
    assert resp.status_code == 400
    assert resp.json() == {"detail": "missing_device_id"}


def test_start_form_without_date_defaults_next_monday_without_intake(monkeypatch):
    """2026-11-23 三拍（用户原话「IF I INPUT ENOUGH INFORMATION, THERE
    SHOULD BE NO POP UP WINDOW」）：纯表单提交（城市+天数齐、没写任何自由
    文字）但请求没带出发日期——H5 老壳缓存把表单日期丢了、或用机 webview
    的 date 控件没落值。R18 的「日期必填」此前把这种已填好的表单弹回行前
    卡；现在按表单默认（下周一，2026-11-03 拍板）补齐并披露，不再弹卡。

    R18 的原意（行程必须有出发日期锚）仍然成立：补出来的日期照样进 plan，
    只是不再拦人。conftest 为其它用例把偏好轮打开，这里按生产口径关掉。
    """
    import app.services.agent.plan as _plan_mod
    from app.api.plan import _next_monday_beijing_iso

    monkeypatch.setattr(_plan_mod, "_PREF_ROUND_ENABLED", False)
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    resp = client_for(agent).post(
        "/api/v1/plan/start",
        json={"cities": ["北京"], "days": 2},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] != "intake"
    assert body.get("session_id")
    expect = _next_monday_beijing_iso()
    assert (body.get("plan") or {}).get("start_date") == expect
    assert any(
        "下周一" in str(a) or "next Monday" in str(a)
        for a in body.get("assumptions") or []
    )


def test_start_form_plus_chitchat_without_date_still_no_intake(monkeypatch):
    """表单已给路线（城市+天数），额外在输入框写一句带娃/慢节奏，但请求没带
    出发日期（老壳缓存丢字段）：仍不能弹行前卡——多写一句话不改变路线，不能
    因此把已填好的表单当「信息不足」。"""
    import app.services.agent.plan as _plan_mod
    from app.api.plan import _next_monday_beijing_iso

    monkeypatch.setattr(_plan_mod, "_PREF_ROUND_ENABLED", False)
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    resp = client_for(agent).post(
        "/api/v1/plan/start",
        json={
            "cities": ["上海", "北京"],
            "city_days": {"北京": 2},
            "days": 2,
            "preferences": "带孩子，节奏慢一点",
            "brief": "带孩子，节奏慢一点",
        },
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] != "intake"
    assert (body.get("plan") or {}).get("start_date") == _next_monday_beijing_iso()


def test_start_card_arrival_date_fills_missing_start_date():
    """行前卡重发只带到达/离开日期（start_date 空）：到达日折成出发日，
    不再二次弹卡。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    resp = client_for(agent).post(
        "/api/v1/plan/start",
        json={
            "cities": ["北京"],
            "days": 2,
            "preferences": "喜欢走路",
            "arrival_date": "2026-11-25",
            "departure_date": "2026-11-26",
        },
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    assert body["plan"]["start_date"] == "2026-11-25"


# --- POST /plan/{session_id}/message ---------------------------------------


def test_message_200_applies_diff_and_returns_change():
    agent = PlanningAgent(StubAdapter([V0_JSON, EDIT_JSON]))
    client = client_for(agent)
    session_id = start(
        client,
        {"cities": ["上海", "杭州"], "days": 3, "preferences": "博物馆"},
    ).json()["session_id"]
    resp = message(client, session_id, "把雷峰塔挪到第三天")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    assert "雷峰塔" in body["reply"]
    assert body["change"]["affected_items_count"] == 1
    # 结束城市杭州=行程终点（2026-11-13 起开放行程不自动回家）：第3天是
    # 完整活动日，挪过来的点直接落在当天，不再有返程腿占晚窗。
    day2 = [i for i in body["plan"]["days"][1]["items"] if i["item_id"] == "v2"]
    day3 = [i for i in body["plan"]["days"][2]["items"] if i["item_id"] == "v2"]
    assert day3 and not day2
    assert not any("mode" in i for i in body["plan"]["days"][2]["items"])


def test_message_unknown_session_returns_404():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    resp = message(client_for(agent), "no-such-session", "改一下")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "session_not_found"}


def test_message_other_device_returns_404():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    session_id = start(client, {"cities": ["北京"], "days": 1}).json()["session_id"]
    resp = message(client, session_id, "改一下", headers={"X-Device-ID": "device-2"})
    assert resp.status_code == 404
    assert resp.json() == {"detail": "session_not_found"}


def test_message_llm_error_degrades_in_conversation():
    # Prod incident 1018: glm flash ReadTimeout on the edit turn -> 502
    # dead end. Contract now: retry once, then a friendly in-band reply;
    # the session and the plan survive.
    agent = PlanningAgent(ExplodingAdapter())
    client = client_for(agent)
    first = start(client, {"cities": ["北京"], "days": 1, "preferences": "博物馆"})
    assert first.status_code == 200  # v0 degrades to a placeholder, not 502
    assert any("LLM 不可用" in a for a in first.json()["assumptions"])
    resp = message(client, first.json()["session_id"], "改一下")
    assert resp.status_code == 200
    body = resp.json()
    assert "模型暂时无响应" in body["reply"]
    assert body["state"] == "ready"
    assert body["plan"]  # plan untouched, still delivered


# --- bilingual city input (H5 typed "Shanghai" used to fall back to Beijing) ---


def test_parse_cities_accepts_english_aliases_in_order():
    assert _parse_cities("Shanghai 5 days") == ["上海"]
    assert _parse_cities("Beijing to Chengdu via Xi'an") == ["北京", "成都", "西安"]
    assert _parse_cities("北京到shanghai，途经 suzhou") == ["北京", "上海", "苏州"]
    assert _parse_cities("no city here") == []


def test_normalize_city_maps_alias_and_keeps_chinese():
    assert _normalize_city("SHANGHAI") == "上海"
    assert _normalize_city("Xi'an") == "西安"
    assert _normalize_city("上海") == "上海"
    assert _normalize_city("  hangzhou ") == "杭州"


def test_start_parses_english_cities_from_preferences():
    # H5 no-session composer sends free text as preferences with no cities;
    # the English names must still start the plan instead of clarify→default.
    # 2026-11-17 LLM-first：24 字起自由输入先烧读点 LLM（2 次重试）再生成。
    agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON, V0_JSON]))
    resp = start(
        client_for(agent), {"days": 2, "preferences": "Shanghai then Hangzhou, museums"}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    assert body["session_id"]


def test_message_clarify_answer_with_english_city_generates_plan():
    # 2026-11-17 LLM-first：补答原句 >=24 字先烧读点 LLM（2 次重试）再生成。
    agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON, V0_JSON]))
    client = client_for(agent)
    session_id = start(client, {}).json()["session_id"]  # clarify: info missing
    resp = message(client, session_id, "Shanghai and Hangzhou, 2 days, museums")
    assert resp.status_code == 200
    assert resp.json()["state"] == "ready"


# --- far link restaurant round: /message payload carries restos + plan -----


class _GeoAmap:
    def __init__(self, food_lat: float) -> None:
        self.food_lat = food_lat

    async def search_poi(self, keywords, *, city=None, page=1):
        if keywords == "景点":
            return [
                {
                    "name": "夫子庙",
                    "city": city or "南京",
                    "category": "风景名胜;古迹",
                    "source_poi_id": "B1",
                    "location": {"lon": 118.78, "lat": 32.00},
                }
            ]
        return [
            {
                "name": keywords,
                "city": city or "南京",
                "category": "餐饮服务;小吃店",
                # poi id 随关键词走：自动午餐搜索与必吃店名检索是不同店
                "source_poi_id": f"F-{keywords}",
                "location": {"lon": 118.78, "lat": self.food_lat},
            }
        ]


class _Reader:
    def __init__(self, digest) -> None:
        self.digest = digest

    async def read(self, url: str):
        return self.digest


def test_message_food_link_far_returns_resto_confirm_payload():
    from app.services.trip_items import TripItemService
    from app.services.web_reader import LinkDigest

    v0 = json.dumps(
        {
            "items": [
                {"name": "夫子庙", "city": "南京", "category": "sight", "day": 1},
            ],
            "assumptions": [],
        },
        ensure_ascii=False,
    )
    sites = json.dumps(
        {"sites": [{"name": "李记锅贴", "kind": "food"}]}, ensure_ascii=False
    )
    agent = PlanningAgent(
        StubAdapter([sites, v0]),
        amap_client=_GeoAmap(food_lat=32.10),
        link_reader=_Reader(
            LinkDigest(
                url="https://xhslink.com/abc", title="南京必吃", text="李记锅贴绝了"
            )
        ),
        trip_items=TripItemService(),
    )
    client = client_for(agent)
    session_id = start(
        client, {"preferences": "按这个吃 https://xhslink.com/abc 规划"}
    ).json()["session_id"]

    resp = message(client, session_id, "南京 2 天")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "resto_confirm"
    assert [r["name"] for r in body["restos"]] == ["李记锅贴"]
    assert body["restos"][0]["nearest_km"] > 5
    assert "超过 5 公里" in body["reply"]
    assert any(d["items"] for d in body["plan"]["days"])  # v0 still delivered

    resp = message(client, session_id, "不安排")
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    names = [i["name"] for d in body["plan"]["days"] for i in d["items"]]
    assert "李记锅贴" not in names


# --- unreadable Trip.com share link: reply + ask paste (R26) -------------

_PLANNER_SHARE_URL = "https://www.trip.com/webapp/tripmap/tripplanner?source=t_online_homepage&locale=en-XX&curr=USD&chatId=108839657713713202&signature=AAEAAQAHcm91ZGVpZE-JuZTIjtCWXsyNum4jV9MMUoFouMt2SBHcmUCnCesr-tripsign"


def test_start_unreadable_planner_link_replies_paste_request():
    """2026-11-23 用户拍板：链接读不到就回复并请用户粘贴内容，不得
    装作读完再弹城市/天数追问。"""
    from app.services.web_reader import LinkDigest

    agent = PlanningAgent(
        StubAdapter([]),
        link_reader=_Reader(
            LinkDigest(
                url=_PLANNER_SHARE_URL,
                reason="share_shell",
                error="Trip.com 行程页在网页端只返回产品介绍",
            )
        ),
    )
    client = client_for(agent)
    body = start(client, {"preferences": f"按这个行程排 {_PLANNER_SHARE_URL}"}).json()
    assert body["state"] == "clarify"
    assert body["clarify"] == [
        "这个 Trip.com 行程链接我这边读不到行程内容：打开只看到产品介绍页，"
        "拿不到你那条 AI 行程。请把行程内容直接粘贴过来（在 Trip.com 行程页"
        "全选复制即可），我按文字给你排。"
    ]
    assert "plan" not in body


def test_message_paste_answer_opens_sequence_ask_after_unreadable_link():
    """「链接读不到→请粘贴」的答复轮：整段行程文字进来必须开
    site_confirm 并带 sequence_ask（keep/replan），不得直接生成。"""
    from app.services.web_reader import LinkDigest

    known = {
        ("北京", n): {"name": n, "city": "北京", "category": "风景名胜"}
        for n in ("天安门广场", "故宫博物院", "慕田峪长城")
    }

    class _Places:
        def candidate_by_name(self, city, name):
            return known.get((city, (name or "").strip()))

        def match_text_names(self, city, text, *, limit=8):
            return [row for (c, n), row in known.items() if c == city and n in text]

    answer = (
        "Beijing 4 days. Day 1: Tiananmen Square in the morning, "
        "then the Forbidden City. Day 4: Mutianyu Great Wall hike."
    )
    agent = PlanningAgent(
        StubAdapter(
            [
                json.dumps(
                    {
                        "sites": [
                            {
                                "name": "天安门广场",
                                "kind": "sight",
                                "city": "北京",
                                "day": 1,
                            },
                            {
                                "name": "故宫博物院",
                                "kind": "sight",
                                "city": "北京",
                                "day": 1,
                            },
                            {
                                "name": "慕田峪长城",
                                "kind": "sight",
                                "city": "北京",
                                "day": 4,
                            },
                        ]
                    },
                    ensure_ascii=False,
                ),
            ]
        ),
        amap_client=NoPoiAmap(),
        link_reader=_Reader(
            LinkDigest(url=_PLANNER_SHARE_URL, reason="share_shell", error="壳页")
        ),
        poi_details=_Places(),
    )
    client = client_for(agent)
    sid = start(client, {"preferences": f"按这个行程排 {_PLANNER_SHARE_URL}"}).json()[
        "session_id"
    ]
    body = message(client, sid, answer).json()
    assert body["state"] == "site_confirm"
    assert body["sequence_ask"]["options"] == ["keep", "replan", "both"]  # R25c 加 both
    assert body["sequence_ask"]["days"] == {
        "天安门广场": 1,
        "故宫博物院": 1,
        "慕田峪长城": 4,
    }


# --- product rule 2026-10-20: sites/confirm endpoint --------------------


class NoPoiAmap:
    async def search_poi(self, keywords, *, city=None, page=1):
        return []


class LinkReaderStub:
    def __init__(self, digest):
        self.digest = digest

    async def read(self, url):
        return self.digest


def test_sites_confirm_endpoint_writes_only_picked():
    from app.services.trip_items import TripItemService
    from app.services.web_reader import LinkDigest

    svc = TripItemService()
    digest = LinkDigest(url="https://x/1", title="杭州两日", text="西湖灵隐寺西溪")
    agent = PlanningAgent(
        StubAdapter(
            [
                V0_JSON,
                json.dumps(
                    {"sites": ["西湖", "灵隐寺", "西溪湿地"]}, ensure_ascii=False
                ),
            ]
        ),
        amap_client=NoPoiAmap(),
        link_reader=LinkReaderStub(digest),
        trip_items=svc,
    )
    client = client_for(agent)
    started = start(
        client, {"cities": ["杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    assert started["state"] == "ready"
    sid = started["session_id"]
    body = message(client, sid, "https://x/1 参考").json()
    assert body["state"] == "site_confirm"
    assert body["sites"] == ["西湖", "灵隐寺", "西溪湿地"]

    # another device cannot confirm someone else's session
    r = client.post(
        f"/api/v1/plan/{sid}/sites/confirm",
        json={"mandatory": ["西湖"]},
        headers={"X-Device-ID": "device-2"},
    )
    assert r.status_code == 404

    r = client.post(
        f"/api/v1/plan/{sid}/sites/confirm",
        json={"mandatory": ["西湖"]},
        headers=DEVICE_HEADERS,
    )
    assert r.status_code == 200
    data = r.json()
    assert data["state"] == "ready"
    assert data["plan"] is not None
    # 2026-11-15 用户拍板：规划期不写心愿行（不复制/不缓存），点选结果记会话
    assert svc.list_groups()["wishlist"] == []
    session = _session(client, agent, sid)
    assert "西湖" in session.wish_sources
    assert "灵隐寺" not in session.wish_sources
    assert "西溪湿地" not in session.wish_sources
    assert "未点选的 2 个地点没有写入心愿单" in data["reply"]
    # 保存行程 = 心愿单落库的唯一写时刻
    r = client.post(
        f"/api/v1/plan/{sid}/save", json={"name": "杭州两日"}, headers=DEVICE_HEADERS
    )
    assert r.status_code == 201
    names = [i["name"] for zone in svc.list_groups().values() for i in zone]
    assert "西湖" in names
    assert "灵隐寺" not in names and "西溪湿地" not in names

    # the round is closed: a second confirm is a 409
    r = client.post(
        f"/api/v1/plan/{sid}/sites/confirm",
        json={"mandatory": ["灵隐寺"]},
        headers=DEVICE_HEADERS,
    )
    assert r.status_code == 409


class BriefPoiStore(PoiDetailStore):
    """底库桩：名字匹配不命中，candidate_by_name 直接落地（简报/图片读点用）。"""

    def __init__(self) -> None:
        super().__init__()

    def match_text_names(self, city, text, *, limit=8):
        return []

    def candidate_by_name(self, city, name):
        return {"name": name, "city": city, "category": "sight"}


def test_start_brief_opens_sites_confirm_round():
    from app.services.trip_items import TripItemService

    svc = TripItemService()
    brief = (
        "北京两日慢慢逛：第一天想去天坛和颐和园，第二天逛逛胡同和博物馆，"
        "喜欢历史建筑和本地小吃，节奏不要太赶，晚上想看夜景，"
        "住宿想住在二环里，交通尽量坐地铁，最后一天想买点伴手礼带回家。"
    )
    assert len(brief) >= 80  # 短句不读（_MIN_BRIEF_LLM_TEXT）
    sites = json.dumps(
        {
            "sites": [
                {"name": "天坛", "kind": "sight", "city": "北京", "day": 1},
                {"name": "颐和园", "kind": "sight", "city": "北京", "day": 2},
            ]
        },
        ensure_ascii=False,
    )
    agent = PlanningAgent(
        StubAdapter([sites, V0_JSON]),
        amap_client=NoPoiAmap(),
        poi_details=BriefPoiStore(),
        trip_items=svc,
    )
    client = client_for(agent)
    body = start(
        client,
        {
            "cities": ["北京"],
            "days": 2,
            "preferences": "历史建筑",
            "brief": brief,
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-21",
        },
    ).json()

    # 先问确认，不出行程、不入库
    assert body["state"] == "site_confirm"
    assert body["sites"] == ["天坛", "颐和园"]
    assert body["sites_source"] == "brief"
    assert set(body["site_cities"]) == set(body["sites"])  # H5 悬停简介需要 city
    assert set(body["site_kinds"]) == set(body["sites"])  # H5 悬停按 sight/food 过滤
    assert "plan" not in body
    assert svc.list_groups()["wishlist"] == []

    sid = body["session_id"]
    r = client.post(
        f"/api/v1/plan/{sid}/sites/confirm",
        json={"mandatory": ["天坛"]},
        headers=DEVICE_HEADERS,
    )
    assert r.status_code == 200
    data = r.json()
    assert data["state"] == "ready"
    assert data["plan"] is not None
    # 2026-11-15 拍板：规划期不写行，点选的必去记在会话
    assert svc.list_groups()["wishlist"] == []
    assert "天坛" in _session(client, agent, sid).wish_sources
    assert "你确认的" in data["reply"]
    r = client.post(
        f"/api/v1/plan/{sid}/save", json={"name": "北京两日"}, headers=DEVICE_HEADERS
    )
    assert r.status_code == 201
    names = [i["name"] for zone in svc.list_groups().values() for i in zone]
    assert "天坛" in names


class VisionStubAdapter(StubAdapter):
    """文字回复照旧，多一个 chat_vision 供图片读点。"""

    def __init__(self, replies: list[str], vision_reply: str) -> None:
        super().__init__(replies)
        self.vision_reply = vision_reply

    async def chat_vision(self, images, prompt: str) -> str:
        return self.vision_reply


def test_images_endpoint_opens_site_round():
    from app.services.trip_items import TripItemService

    svc = TripItemService()
    agent = PlanningAgent(
        VisionStubAdapter(
            [V0_JSON],
            json.dumps(
                {"sites": [{"name": "天坛", "kind": "sight", "city": "北京"}]},
                ensure_ascii=False,
            ),
        ),
        amap_client=NoPoiAmap(),
        poi_details=BriefPoiStore(),
        trip_items=svc,
    )
    client = client_for(agent)
    started = start(
        client, {"cities": ["北京"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = started["session_id"]

    r = client.post(
        f"/api/v1/plan/{sid}/images",
        files={"files": ("note.png", b"\x89PNG\r\n", "image/png")},
        headers=DEVICE_HEADERS,
    )
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "site_confirm"
    assert body["sites"] == ["天坛"]
    assert body["sites_source"] == "image"
    assert set(body["site_cities"]) == set(body["sites"])  # H5 悬停简介需要 city
    assert set(body["site_kinds"]) == set(body["sites"])  # H5 悬停按 sight/food 过滤
    assert svc.list_groups()["wishlist"] == []  # 确认前不入库

    r = client.post(
        f"/api/v1/plan/{sid}/sites/confirm",
        json={"mandatory": ["天坛"]},
        headers=DEVICE_HEADERS,
    )
    assert r.status_code == 200
    data = r.json()
    assert data["state"] == "ready"
    # 2026-11-15 拍板：规划期不写行；保存才物化
    assert svc.list_groups()["wishlist"] == []
    assert "天坛" in _session(client, agent, sid).wish_sources
    r = client.post(
        f"/api/v1/plan/{sid}/save", json={"name": "北京两日"}, headers=DEVICE_HEADERS
    )
    assert r.status_code == 201
    names = [i["name"] for zone in svc.list_groups().values() for i in zone]
    assert "天坛" in names


# --- POST /plan/{id}/save：显式落库（2026-10-20 产品规则） -------------------


def test_save_upserts_record_and_freezes_snapshot():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "地标美食"}
    ).json()
    sid = body["session_id"]
    iid = body["plan"]["itinerary_id"]
    resp = client.post(
        f"/api/v1/plan/{sid}/save", json={"name": "江浙两日"}, headers=DEVICE_HEADERS
    )
    assert resp.status_code == 201
    meta = resp.json()
    assert meta["name"] == "江浙两日"
    assert meta["sync_version"] == 1
    assert "plan" not in meta
    got = client.get(f"/api/v1/itineraries/{iid}", headers=DEVICE_HEADERS)
    assert got.status_code == 200
    assert got.json()["snapshots"][0]["name"] == "江浙两日"


def test_save_persists_start_date_for_old_itineraries():
    # 旧行程自愈（2026-10-25）：itinEdit 对没存过出发日期的行程缺省今天，
    # 保存时随请求落库——下次打开不再日期/天气双盲
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "地标美食"}
    ).json()
    sid, iid = body["session_id"], body["plan"]["itinerary_id"]
    resp = client.post(
        f"/api/v1/plan/{sid}/save",
        json={"name": "自愈", "start_date": "2026-11-01"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 201
    reopened = client.post(
        f"/api/v1/plan/from-itinerary/{iid}", json={}, headers=DEVICE_HEADERS
    )
    assert reopened.status_code == 201
    assert reopened.json()["plan"]["start_date"] == "2026-11-01"


def test_save_before_any_plan_returns_400():
    agent = PlanningAgent(StubAdapter([]))
    client = client_for(agent)
    resp = start(client, {})  # no cities -> clarify, plan stays None
    assert resp.status_code == 200
    assert resp.json()["state"] == "clarify"
    sid = resp.json()["session_id"]
    resp = client.post(f"/api/v1/plan/{sid}/save", json={}, headers=DEVICE_HEADERS)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "nothing_to_save"


def test_save_unknown_or_foreign_session_404():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    sid = start(client, {"cities": ["上海"], "days": 1}).json()["session_id"]
    assert (
        client.post(
            f"/api/v1/plan/{sid}/save", json={}, headers={"X-Device-ID": "device-2"}
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/plan/snap_unknown/save", json={}, headers=DEVICE_HEADERS
        ).status_code
        == 404
    )


def test_save_quota_denied_returns_402_with_trigger():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    app.dependency_overrides[get_entitlement_service] = lambda: EntitlementService(
        InMemoryQuotaStore(), rules=[], quotas={"snapshot_limit": 0}
    )
    client = TestClient(app)
    sid = start(
        client, {"cities": ["上海"], "days": 1, "preferences": "地标美食"}
    ).json()["session_id"]
    resp = client.post(f"/api/v1/plan/{sid}/save", json={}, headers=DEVICE_HEADERS)
    assert resp.status_code == 402
    assert resp.json()["detail"]["paywall_trigger"] == "snapshot_limit_hit"


def test_save_claims_to_account_via_auth_dependency():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    app.dependency_overrides[_account_from_auth] = lambda: "acc-1"
    client = TestClient(app)
    body = start(
        client, {"cities": ["上海"], "days": 1, "preferences": "地标美食"}
    ).json()
    sid, iid = body["session_id"], body["plan"]["itinerary_id"]
    # 认证依赖已被 override：设备头即可触发账号认领断言
    assert (
        client.post(
            f"/api/v1/plan/{sid}/save", json={}, headers=DEVICE_HEADERS
        ).status_code
        == 201
    )
    got = client.get(f"/api/v1/itineraries/{iid}", headers=DEVICE_HEADERS)
    assert got.status_code == 200
    assert got.json()["owner_account_id"] == "acc-1"


# --- POST /plan/from-itinerary/{id}：「行程」页 ✏️ 修改（2026-10-20）------


def test_from_itinerary_opens_ready_session_and_round_trips_save():
    agent = PlanningAgent(StubAdapter([V0_JSON, EDIT_JSON]))
    app = make_app(agent)
    app.dependency_overrides[get_entitlement_service] = lambda: EntitlementService(
        InMemoryQuotaStore(), rules=[], quotas={"snapshot_limit": 3}
    )
    client = TestClient(app)
    saved = start(
        client,
        {
            "cities": ["上海", "杭州"],
            "days": 3,
            "preferences": "博物馆",
            "start_date": "2026-10-25",
        },
    ).json()
    iid = saved["plan"]["itinerary_id"]
    assert saved["plan"]["start_date"] == "2026-10-25"
    assert (
        client.post(
            f"/api/v1/plan/{saved['session_id']}/save",
            json={},
            headers=DEVICE_HEADERS,
        ).status_code
        == 201
    )
    resp = client.post(
        f"/api/v1/plan/from-itinerary/{iid}", json={}, headers=DEVICE_HEADERS
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["state"] == "ready"
    assert body["session_id"]
    assert body["plan"]["itinerary_id"] == iid  # 同一行程：保存覆盖原记录
    assert body["plan"]["cities"] == ["上海", "杭州"]
    # 出发日期随快照持久化：保存→重开一路带回（行程卡日期/天气基准）
    assert body["plan"]["start_date"] == "2026-10-25"
    # 载入后可继续对话修改，再保存 = 同一条行程的新版本 + 新快照。
    edited = message(client, body["session_id"], "把雷峰塔挪到第三天")
    assert edited.status_code == 200
    assert edited.json()["plan"]["itinerary_id"] == iid
    assert (
        client.post(
            f"/api/v1/plan/{body['session_id']}/save",
            json={},
            headers=DEVICE_HEADERS,
        ).status_code
        == 201
    )
    rec = client.get(f"/api/v1/itineraries/{iid}", headers=DEVICE_HEADERS).json()
    assert rec["working_sync_version"] == 2
    assert len(rec["snapshots"]) == 2
    # 时间戳语义（2026-10-20）：created_at 是首存时间，updated_at 随再保存刷新。
    created = datetime.fromisoformat(rec["created_at"])
    updated = datetime.fromisoformat(rec["updated_at"])
    assert updated >= created


# --- 新行程简报：「重新规划」不再回到上次行程（2026-11-13）----------------


def test_trip_brief_parser_separates_new_trip_from_edit():
    from app.services.agent.plan import _is_new_trip_request, _trip_brief

    # 整趟行程（起止两城 + 天数）：新行程
    assert _trip_brief("从北京出发，去成都玩3天") == (["北京", "成都"], 3)
    assert _is_new_trip_request("从北京出发，去成都玩3天")
    # 单城 + 重开语气：也算新行程
    assert _is_new_trip_request("重新规划：成都 3 天")
    # 改当前行程的话术不得被误判成换行程
    assert not _is_new_trip_request("把雷峰塔挪到第三天")
    assert not _is_new_trip_request("加一天，去苏州玩")
    assert not _is_new_trip_request("外滩怎么走")


def test_message_new_trip_brief_restarts_and_leaves_old_itinerary_untouched():
    """✏️ 修改会话里说出另一趟完整行程：后端重开新会话，旧行程不动。

    2026-11-13 事故：旧逻辑按修改回合处理，把「去成都玩3天」当成景点塞进
    上海行程第 1 天，用户看到的就是「重新规划又回到上次行程」。
    """
    agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    saved = start(
        client, {"cities": ["上海", "杭州"], "days": 3, "preferences": "博物馆"}
    ).json()
    iid = saved["plan"]["itinerary_id"]
    assert (
        client.post(
            f"/api/v1/plan/{saved['session_id']}/save",
            json={},
            headers=DEVICE_HEADERS,
        ).status_code
        == 201
    )
    loaded = client.post(
        f"/api/v1/plan/from-itinerary/{iid}", json={}, headers=DEVICE_HEADERS
    ).json()
    resp = message(client, loaded["session_id"], "从北京出发，去成都玩3天")
    assert resp.status_code == 200
    body = resp.json()
    # 换局：新 session_id + 新路线，绝不是旧会话的又一个版本
    assert body["session_id"] and body["session_id"] != loaded["session_id"]
    assert body["new_trip"] is True
    assert body["plan"]["cities"] == ["北京", "成都"]
    assert len(body["plan"]["days"]) == 3
    assert body["plan"]["itinerary_id"] != iid
    # 旧行程原样：工作版本与快照都没被这轮对话改过
    rec = client.get(f"/api/v1/itineraries/{iid}", headers=DEVICE_HEADERS).json()
    assert rec["plan"]["cities"] == ["上海", "杭州"]
    assert rec["working_sync_version"] == 1
    assert len(rec["snapshots"]) == 1


def test_message_edit_wording_does_not_restart_session():
    agent = PlanningAgent(StubAdapter([V0_JSON, EDIT_JSON]))
    client = client_for(agent)
    sid = start(
        client, {"cities": ["上海", "杭州"], "days": 3, "preferences": "博物馆"}
    ).json()["session_id"]
    body = message(client, sid, "加一天，去苏州玩").json()
    assert body["session_id"] == sid  # 同一个会话：这是改行程，不是换行程
    assert not body.get("new_trip")


def test_start_brief_overrides_prefilled_form_route():
    """「重新规划」把上次参数回填进表单后，自由输入那句才是新设置：
    文字与表单不一致先出 confirm_route，用户选文字（route_source=brief）
    后按简报路线生成（2026-11-14 用户拍板「冲突必须确认」）。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client,
        {
            "cities": ["上海", "杭州"],
            "days": 3,
            "preferences": "博物馆",
            "brief": "从北京出发，去成都玩2天",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-21",
        },
    ).json()
    assert body["state"] == "confirm_route"
    assert body["text_route"]["cities"] == ["北京", "成都"]
    assert body["text_route"]["days"] == 2
    body = start(
        client,
        {
            "cities": ["上海", "杭州"],
            "days": 3,
            "preferences": "博物馆",
            "brief": "从北京出发，去成都玩2天",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-21",
            "route_source": "brief",
        },
    ).json()
    assert body["plan"]["cities"] == ["北京", "成都"]
    assert len(body["plan"]["days"]) == 2


def test_start_brief_single_city_keeps_form_origin():
    """简报只报目的地：confirm 后选文字，出发城沿用表单（北京→成都）。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client,
        {
            "cities": ["北京", "上海"],
            "days": 2,
            "preferences": "博物馆",
            "brief": "成都2天",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-21",
        },
    ).json()
    assert body["state"] == "confirm_route"
    assert body["text_route"]["cities"] == ["北京", "成都"]
    body = start(
        client,
        {
            "cities": ["北京", "上海"],
            "days": 2,
            "preferences": "博物馆",
            "brief": "成都2天",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-21",
            "route_source": "brief",
        },
    ).json()
    assert body["plan"]["cities"] == ["北京", "成都"]


def test_from_itinerary_session_lang_follows_x_lang_header():
    """✏️ 修改会话语言随 X-Lang 头（2026-10-30 修复）：建档漏 lang 时
    编辑回合系统提示词不挂英文输出指令，英文界面下 LLM 回复恒中文。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    app.add_middleware(LangMiddleware)  # 生产在 app/main.py 挂载，同链路
    client = TestClient(app)
    saved = start(
        client, {"cities": ["上海", "杭州"], "days": 3, "preferences": "博物馆"}
    ).json()
    iid = saved["plan"]["itinerary_id"]
    assert (
        client.post(
            f"/api/v1/plan/{saved['session_id']}/save",
            json={},
            headers=DEVICE_HEADERS,
        ).status_code
        == 201
    )
    en = client.post(
        f"/api/v1/plan/from-itinerary/{iid}",
        json={},
        headers={**DEVICE_HEADERS, "X-Lang": "en"},
    )
    assert en.status_code == 201
    store = app.dependency_overrides[get_plan_sessions]()
    session_en = store.get(en.json()["session_id"], device_id="device-1")
    assert session_en.lang == "en"
    assert "MUST be natural English" in PlanningAgent._edit_system_prompt(session_en)
    # 不带头的默认（中文站）行为不变：无英文输出指令
    zh = client.post(
        f"/api/v1/plan/from-itinerary/{iid}", json={}, headers=DEVICE_HEADERS
    )
    assert zh.status_code == 201
    session_zh = store.get(zh.json()["session_id"], device_id="device-1")
    assert session_zh.lang != "en"
    assert "MUST be natural English" not in PlanningAgent._edit_system_prompt(
        session_zh
    )


def test_from_itinerary_unknown_or_foreign_id_404():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    saved = start(
        client, {"cities": ["上海"], "days": 2, "preferences": "博物馆"}
    ).json()
    iid = saved["plan"]["itinerary_id"]
    client.post(
        f"/api/v1/plan/{saved['session_id']}/save",
        json={},
        headers=DEVICE_HEADERS,
    )
    foreign = {"X-Device-ID": "device-2"}
    assert (
        client.post(
            f"/api/v1/plan/from-itinerary/{iid}", json={}, headers=foreign
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/plan/from-itinerary/it_none",
            json={},
            headers=DEVICE_HEADERS,
        ).status_code
        == 404
    )
    # 原行程不受伤：物主仍可打开。
    assert (
        client.post(
            f"/api/v1/plan/from-itinerary/{iid}",
            json={},
            headers=DEVICE_HEADERS,
        ).status_code
        == 201
    )


def test_from_itinerary_missing_device_id_returns_400():
    agent = PlanningAgent(StubAdapter([]))
    client = client_for(agent)
    resp = client.post("/api/v1/plan/from-itinerary/it_none", json={})
    assert resp.status_code == 400
    assert resp.json()["detail"] == "missing_device_id"


# --- POST /plan/{id}/items/{item_id}/pin + /delete（2026-10-20）-------------


class UnwantRecorder:
    """trip-item service stub: mark_unwanted + an empty wishlist."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, str | None]] = []

    def list_groups(
        self,
        itinerary_id: str | None = None,
        owner_device_id: str | None = None,
        owner_account_id: str | None = None,
    ) -> dict:
        # 2026-11-22 F2：_absorb_wishlist 按账号归属读取，第三参必到。
        return {"wishlist": [], "scheduled": [], "booked": [], "unwanted": []}

    def mark_unwanted(self, name, *, itinerary_id=None, city=None):
        self.calls.append((name, itinerary_id, city))
        return {"name": name, "status": "unwanted"}

    def mark_excluded(
        self,
        name,
        *,
        itinerary_id=None,
        city=None,
        draft_session_id=None,
        owner_account_id=None,
    ):
        # 2026-11-13 拍板：删站点 = 回心愿单 + EXCLUSION（同一处记账）
        self.calls.append((name, itinerary_id, city))
        return {"name": name, "status": "wishlist", "exclusion_flag": True}


def _visit(body: dict, name: str) -> dict:
    return next(
        i
        for d in body["plan"]["days"]
        for i in d["items"]
        if i.get("name") == name and "mode" not in i
    )


def test_pin_and_unpin_flip_pinned_in_plan():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    vid = _visit(body, "西湖")["item_id"]
    resp = client.post(
        f"/api/v1/plan/{body['session_id']}/items/{vid}/pin",
        json={"pinned": True},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["reply"] == "已钉住 西湖"
    assert _visit(data, "西湖")["pinned"] is True
    resp = client.post(
        f"/api/v1/plan/{body['session_id']}/items/{vid}/pin",
        json={"pinned": False},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["reply"] == "已取消钉住 西湖"
    assert _visit(data, "西湖")["pinned"] is False


def test_pin_guard_chain_400_404():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海"], "days": 1, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    # missing device header
    resp = client.post(f"/api/v1/plan/{sid}/items/v1/pin", json={"pinned": True})
    assert resp.status_code == 400
    assert resp.json() == {"detail": "missing_device_id"}
    # foreign/unknown session
    resp = client.post(
        "/api/v1/plan/no-such/items/v1/pin",
        json={"pinned": True},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "session_not_found"}
    # unknown item
    resp = client.post(
        f"/api/v1/plan/{sid}/items/v_none/pin",
        json={"pinned": True},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "item_not_found"}


def test_pin_requires_time_returns_422():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    store = app.dependency_overrides[get_plan_sessions]()
    client = TestClient(app)
    body = start(
        client, {"cities": ["上海"], "days": 1, "preferences": "博物馆"}
    ).json()
    session = store.get(body["session_id"], device_id="device-1")
    item = next(
        i for d in session.plan.days for i in d.items if isinstance(i, VisitItem)
    )
    item.start_time = None
    item.end_time = None
    resp = client.post(
        f"/api/v1/plan/{body['session_id']}/items/{item.item_id}/pin",
        json={"pinned": True},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 422
    assert resp.json() == {"detail": "pinned_requires_time"}


def test_delete_removes_pinned_item_and_marks_unwanted():
    svc = UnwantRecorder()
    agent = PlanningAgent(StubAdapter([V0_JSON]), trip_items=svc)
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid, iid = body["session_id"], body["plan"]["itinerary_id"]
    vid = _visit(body, "雷峰塔")["item_id"]
    pinned = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/pin",
        json={"pinned": True},
        headers=DEVICE_HEADERS,
    )
    assert pinned.status_code == 200
    resp = client.post(f"/api/v1/plan/{sid}/items/{vid}/delete", headers=DEVICE_HEADERS)
    assert resp.status_code == 200
    data = resp.json()
    names = [i.get("name") for d in data["plan"]["days"] for i in d["items"]]
    assert "雷峰塔" not in names  # pinned item is NOT blocked by rule 19
    assert data["reply"] == "已删除 雷峰塔，已记入不想去"
    # 2026-11-15 拍板：规划期不写库——排除项先记会话，保存时打 EXCLUSION
    assert svc.calls == []
    assert "雷峰塔" in _session(client, agent, sid).avoid_sites
    r = client.post(
        f"/api/v1/plan/{sid}/save", json={"name": "沪杭两日"}, headers=DEVICE_HEADERS
    )
    assert r.status_code == 201
    # 城市留档来自会话 site_cities（删卡时该点已不在行程，按会话城市兜底）
    assert [c[0] for c in svc.calls] == ["雷峰塔"]
    assert svc.calls[0][1] == iid


def test_delete_guard_chain_400_404():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海"], "days": 1, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    resp = client.post(f"/api/v1/plan/{sid}/items/v1/delete")
    assert resp.status_code == 400
    assert resp.json() == {"detail": "missing_device_id"}
    resp = client.post("/api/v1/plan/no-such/items/v1/delete", headers=DEVICE_HEADERS)
    assert resp.status_code == 404
    assert resp.json() == {"detail": "session_not_found"}
    resp = client.post(
        f"/api/v1/plan/{sid}/items/v_none/delete", headers=DEVICE_HEADERS
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "item_not_found"}


def _delete_reflow_visit(iid, name, start, end, dur, **kw):
    from datetime import time as dtime

    return VisitItem(
        item_id=iid,
        name=name,
        category=kw.pop("category", "sight"),
        city="北京",
        day=1,
        start_time=dtime(*start),
        end_time=dtime(*end),
        duration_minutes=dur,
        **kw,
    )


def _delete_reflow_app(items):
    agent = PlanningAgent(StubAdapter([]))
    app = make_app(agent)
    store = app.dependency_overrides[get_plan_sessions]()
    store.save(
        PlanSession(
            session_id="s-del",
            device_id="device-1",
            state="ready",
            plan=ItineraryPlan(
                itinerary_id="it-del",
                cities=["北京"],
                days=[DayPlan(day=1, base_city="北京", items=items)],
            ),
        )
    )
    return app


def test_delete_reflows_following_cards_up_same_day():
    """删卡后当天后面的卡上移补位（2026-11-15 用户：删天安门后故宫没调整）。"""
    tian = _delete_reflow_visit("v1", "天安门广场", (8, 30), (10, 0), 90)
    gugong = _delete_reflow_visit("v2", "故宫博物院", (10, 30), (12, 30), 120)
    lunch = _delete_reflow_visit(
        "food-lunch-ph-d1",
        "午饭（自由安排）",
        (12, 30),
        (13, 0),
        30,
        category="food",
        soft_pin=True,
    )
    tiantan = _delete_reflow_visit("v3", "天坛", (13, 0), (14, 0), 60)
    app = _delete_reflow_app([tian, gugong, lunch, tiantan])
    with TestClient(app) as client:
        resp = client.post("/api/v1/plan/s-del/items/v1/delete", headers=DEVICE_HEADERS)
    assert resp.status_code == 200
    got = {i["name"]: i for d in resp.json()["plan"]["days"] for i in d["items"]}
    assert got["故宫博物院"]["start_time"] == "08:30:00"
    assert got["故宫博物院"]["end_time"] == "10:30:00"
    assert got["天坛"]["start_time"] >= got["故宫博物院"]["end_time"]
    assert got["午饭（自由安排）"]["start_time"] >= got["故宫博物院"]["end_time"]


def test_delete_reflow_lunch_placeholder_does_not_block_morning():
    """12:00 午饭软占位不挡游标（2026-11-15 实测复现：删 08:30 天安门后
    后面的恭王府仍卡在 13:00，因为游标被 12:00 的午饭占位顶到 13:00）。"""
    tian = _delete_reflow_visit("v1", "天安门广场", (8, 30), (10, 0), 90)
    lunch = _delete_reflow_visit(
        "food-lunch-ph-d1",
        "午饭（自由安排）",
        (12, 0),
        (13, 0),
        60,
        category="food",
        soft_pin=True,
    )
    gongwang = _delete_reflow_visit("v2", "恭王府", (13, 0), (15, 0), 120)
    zhonggu = _delete_reflow_visit("v3", "钟鼓楼", (15, 30), (17, 0), 90)
    app = _delete_reflow_app([tian, lunch, gongwang, zhonggu])
    with TestClient(app) as client:
        resp = client.post("/api/v1/plan/s-del/items/v1/delete", headers=DEVICE_HEADERS)
    assert resp.status_code == 200
    got = {i["name"]: i for d in resp.json()["plan"]["days"] for i in d["items"]}
    assert got["恭王府"]["start_time"] == "08:30:00"
    assert got["钟鼓楼"]["start_time"] >= got["恭王府"]["end_time"]
    assert got["午饭（自由安排）"]["start_time"] >= got["钟鼓楼"]["end_time"]


def test_delete_reflows_engine_pinned_must_visit():
    """引擎锁定的必去（must+pinned）也随删除上移：钉的是「别挪天/别丢」，
    前一张没了最佳档位就变，必须重排（否则 08:30-10:30 空着）。"""
    tian = _delete_reflow_visit(
        "v1", "天安门广场", (8, 30), (10, 0), 90, pinned=True, must=True
    )
    gugong = _delete_reflow_visit(
        "v2", "故宫博物院", (10, 30), (12, 30), 120, pinned=True, must=True
    )
    tiantan = _delete_reflow_visit("v3", "天坛", (13, 0), (14, 0), 60)
    app = _delete_reflow_app([tian, gugong, tiantan])
    with TestClient(app) as client:
        resp = client.post("/api/v1/plan/s-del/items/v1/delete", headers=DEVICE_HEADERS)
    assert resp.status_code == 200
    got = {i["name"]: i for d in resp.json()["plan"]["days"] for i in d["items"]}
    assert got["故宫博物院"]["start_time"] == "08:30:00"
    assert got["故宫博物院"]["pinned"] is True


def test_delete_keeps_user_pinned_card_and_says_so():
    """用户手钉卡（pinned 非 must）不随删除移动（铁律 19），回复点名说明。"""
    tian = _delete_reflow_visit("v1", "天安门广场", (8, 30), (10, 0), 90)
    gugong = _delete_reflow_visit(
        "v2", "故宫博物院", (10, 30), (12, 30), 120, pinned=True
    )
    tiantan = _delete_reflow_visit("v3", "天坛", (13, 0), (14, 0), 60)
    app = _delete_reflow_app([tian, gugong, tiantan])
    with TestClient(app) as client:
        resp = client.post("/api/v1/plan/s-del/items/v1/delete", headers=DEVICE_HEADERS)
    assert resp.status_code == 200
    data = resp.json()
    got = {i["name"]: i for d in data["plan"]["days"] for i in d["items"]}
    assert got["故宫博物院"]["start_time"] == "10:30:00"
    assert got["天坛"]["start_time"] >= "10:30:00"
    assert "钉住" in data["reply"]


# --- POST /plan/{id}/items/{item_id}/move（2026-10-24 规划页拖拽）-----------


def _append_visit(session, day: int, item_id: str, name: str, h: int, m: int, dur: int):
    from datetime import time as dtime

    target = next(d for d in session.plan.days if d.day == day)
    target.items.append(
        VisitItem(
            item_id=item_id,
            name=name,
            city="杭州",
            day=day,
            start_time=dtime(h, m),
            end_time=dtime(h + dur // 60, m + dur % 60),
            duration_minutes=dur,
        )
    )


def _day_visits(body: dict, day_no: int) -> list[dict]:
    day = next(d for d in body["plan"]["days"] if d["day"] == day_no)
    # 午饭占位件是餐窗不是景点（2026-10-31 午餐保底）：行程形状断言排除
    return [
        i
        for i in day["items"]
        if (
            "mode" not in i
            and not i.get("item_id", "").startswith("food-lunch-ph")
            # R12：交通桥卡（leg-bridge-*）是渲染件不是景点
            and not i.get("item_id", "").startswith("leg-bridge-")
            # 晚饭占位件同理（2026-11-07 起每晚都有餐窗占位）
            and not i.get("item_id", "").startswith("food-dinner-ph")
            # 酒店入住卡/每晚酒店卡/次日晨卡无坐标/不回填（2026-11-01/11-07/11-13）
            and not i.get("item_id", "").startswith("hotel-checkin")
            and not i.get("item_id", "").startswith("hotel-night")
            and not i.get("item_id", "").startswith("hotel-morning")
        )
    ]


def test_move_same_day_reorder_resequences_times():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    store = app.dependency_overrides[get_plan_sessions]()
    session = store.get(sid, device_id="device-1")
    # 08:00 火车闸（2026-11-03）：day1 火车改 12:10-13:14 抵，落地后仅容
    # 一个白天点——同日重排机制改挂无转场的 day2 全天验证。
    _append_visit(session, 2, "v4", "灵隐寺", 13, 0, 90)
    _append_visit(session, 2, "v5", "河坊街", 16, 0, 60)
    # 夹具口径（2026-11-16）：城市表末尾不再自动合成回程腿——本用例要验
    # 的「离城日上午闸」得自己把 17:00 返程腿放回 day2。
    session.plan.days[1].items.append(
        TransferItem(
            item_id="t-return",
            day=2,
            seq=9,
            mode="flight",
            from_city="杭州",
            to_city="上海",
            start_time=time(17, 0),
            end_time=time(20, 0),
            duration_minutes=180,
        )
    )
    resp = client.post(
        f"/api/v1/plan/{sid}/items/v5/move",
        json={"day": 2, "after_item_id": "v2"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    visits = _day_visits(data, 2)
    # 2026-11-13 拍板「未安排（无时刻灰卡）不显示」：灵隐寺过正午闸留空
    # 披露后是无时刻非钉卡——下发响应剔除（内部工作副本原样保留，见下）。
    assert [v["item_id"] for v in visits] == ["v2", "v5"]
    slots = [(v["start_time"], v["end_time"]) for v in visits]
    # 离城日上午闸（2026-11-03 拍板）：days=2 时 day2 是 17:00 返程日——
    # 挪头重排后晨窗装 v2+v5（10:30 起是腿垫非游标跳，闸天不跳 12 点），
    # 灵隐寺 90 分钟 11:30 起 13:00 收尾过正午闸→留空披露，不塞午后。
    assert slots[0][0] and slots[0][1] <= "12:00:00"
    assert slots[1][0] and slots[1][1] <= "12:00:00"
    assert slots[1][0] >= slots[0][1]  # 时链单调不重叠
    # 出口过滤只动下发层：会话工作副本里 v4 仍是无时刻卡，重排/清算照管
    saved = store.get(sid, device_id="device-1")
    v4 = next(
        i
        for d in saved.plan.days
        for i in d.items
        if getattr(i, "item_id", None) == "v4"
    )
    assert v4.start_time is None and v4.end_time is None


def test_move_cross_day_to_head():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    # 08:00 火车闸（2026-11-03）：day1 落地后仅容一个点，跨天挪头改挂
    # day1→day2 方向（西湖挪去 day2 头部）。回程腿自己补（夹具不再自动合成）。
    _app = client.app
    store = _app.dependency_overrides[get_plan_sessions]()
    _sess = store.get(sid, device_id="device-1")
    _sess.plan.days[1].items.append(
        TransferItem(
            item_id="t-return",
            day=2,
            seq=9,
            mode="flight",
            from_city="杭州",
            to_city="上海",
            start_time=time(17, 0),
            end_time=time(20, 0),
            duration_minutes=180,
        )
    )
    resp = client.post(
        f"/api/v1/plan/{sid}/items/v1/move",
        json={"day": 2, "after_item_id": None},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert _visit(data, "西湖")["day"] == 2
    assert not _day_visits(data, 1)  # 原天不再有景点
    names2 = [v["item_id"] for v in _day_visits(data, 2)]
    assert names2 == ["v1", "v2"]  # after=None → 插到当天第一个景点前
    slots = {
        v["item_id"]: (v["start_time"], v["end_time"]) for v in _day_visits(data, 2)
    }
    # 离城日上午闸（2026-11-03 拍板）：days=2 时 day2 是 17:00 返程日，
    # 景点都须正午闸前收尾；西湖缩 75'（2026-11-04 大点闸 fixture 适配）
    # 后 9:00-10:15+腿垫，雷峰塔 60' 也排进晨窗成时链。
    assert slots["v1"][0] and slots["v1"][1] <= "12:00:00"
    assert slots["v2"][0] and slots["v2"][1] <= "12:00:00"
    assert slots["v2"][0] >= slots["v1"][1]  # 时链单调不重叠


def test_move_transfer_leg_to_previous_day_evening_via_api():
    """2026-12-04 用户实报「城市间交通腿拖到前一天晚上失败」端到端回归：
    落点=前一天末尾时，腿要退到当天末卡之后（不是被 fallback 按原时刻顶回
    早上），次日城序随腿改，接口 200 且住宿卡收口不抛错。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    store = client.app.dependency_overrides[get_plan_sessions]()
    session = store.get(sid, device_id="device-1")
    session.plan.days[1].items.append(
        TransferItem(
            item_id="t-return",
            day=2,
            seq=9,
            mode="flight",
            from_city="杭州",
            to_city="上海",
            start_time=time(17, 0),
            end_time=time(20, 0),
            duration_minutes=180,
        )
    )
    day1 = session.plan.days[0]
    anchor = next(
        i.item_id
        for i in reversed(day1.items)
        if isinstance(i, VisitItem) and (i.category or "") not in ("food", "hotel")
    )
    resp = client.post(
        f"/api/v1/plan/{sid}/items/t-return/move",
        json={"day": 1, "after_item_id": anchor},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    plan = resp.json()["plan"]
    d1_legs = [
        it
        for it in next(d for d in plan["days"] if d["day"] == 1)["items"]
        if it.get("from_city") and it.get("to_city")
    ]
    moved = next(it for it in d1_legs if it["item_id"] == "t-return")
    assert moved["start_time"] > "12:00:00"  # 退到当天后半场，不是早上
    assert moved["end_time"] > moved["start_time"]
    # 腿换天 → 次日醒来城跟着改成到达城
    assert next(d for d in plan["days"] if d["day"] == 2)["base_city"] == "上海"


def test_move_pinned_item_returns_422():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid, vid = body["session_id"], _visit(body, "西湖")["item_id"]
    pinned = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/pin",
        json={"pinned": True},
        headers=DEVICE_HEADERS,
    )
    assert pinned.status_code == 200
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/move",
        json={"day": 1, "after_item_id": None},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 422
    assert resp.json() == {"detail": "pinned_locked"}


def test_move_guard_chain_400_404_422():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    resp = client.post(f"/api/v1/plan/{sid}/items/v1/move", json={"day": 1})
    assert resp.status_code == 400
    assert resp.json() == {"detail": "missing_device_id"}
    resp = client.post(
        "/api/v1/plan/no-such/items/v1/move",
        json={"day": 1},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "session_not_found"}
    resp = client.post(
        f"/api/v1/plan/{sid}/items/v_none/move",
        json={"day": 1},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "item_not_found"}
    resp = client.post(
        f"/api/v1/plan/{sid}/items/v1/move",
        json={"day": 99},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 422
    assert resp.json() == {"detail": "day_not_found"}
    # 落点锚放宽（2026-12-03 用户令「要允许重排」）：认不出的 after_item_id
    # （前端落点前一格是响应副本渲染件桥卡/打车卡，或并发编辑刚删了锚卡）
    # 不再 422 打断拖拽——降级为「落到当天日首」，用户拖拽照样生效。
    resp = client.post(
        f"/api/v1/plan/{sid}/items/v1/move",
        json={"day": 1, "after_item_id": "v_none"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    assert resp.json().get("plan") is not None


def test_fallback_sequence_keeps_list_order_then_sorts_by_time():
    """2026-10-24 拖拽回归：重排必须按列表顺序游标推进（后项不得回插到
    前项之前的空档），排完当天列表按 start_time 排序、无时间垫底。"""
    from datetime import time as dtime

    from app.services.agent.plan import _fallback_sequence_times
    from app.services.itinerary import DayPlan, ItineraryPlan, TransferItem

    plan = ItineraryPlan(
        itinerary_id="t",
        cities=["成都"],
        days=[
            DayPlan(
                day=1,
                base_city="成都",
                items=[
                    TransferItem(
                        item_id="x1",
                        day=1,
                        seq=0,
                        from_city="重庆",
                        to_city="成都",
                        start_time=dtime(9, 35),
                        end_time=dtime(11, 17),
                    ),
                    VisitItem(
                        item_id="v1",
                        name="甲",
                        city="成都",
                        day=1,
                        duration_minutes=60,
                    ),
                    VisitItem(
                        item_id="v2",
                        name="乙",
                        city="成都",
                        day=1,
                        duration_minutes=120,
                    ),
                    VisitItem(
                        item_id="v3",
                        name="丙",
                        city="成都",
                        day=1,
                        duration_minutes=90,
                    ),
                    VisitItem(
                        item_id="v4",
                        name="夜游",
                        city="成都",
                        day=1,
                        start_time=dtime(17, 17),
                        end_time=dtime(18, 47),
                        duration_minutes=90,
                        pinned=True,
                    ),
                ],
            )
        ],
    )
    # 拖拽权威路径语义（10-24）：keep_list_order=True 保护列表顺序游标
    # （引擎自动路径的 11-04 大点先排排序见 test_big_afternoon_rules）。
    _fallback_sequence_times(plan, keep_list_order=True)
    visits = [i for i in plan.days[0].items if not getattr(i, "from_city", None)]
    seq = [(v.name, v.start_time) for v in visits if v.start_time is not None]
    starts = [t for _, t in seq]
    assert starts == sorted(starts)  # 展示顺序=时间顺序
    # 2026-11-14 拍板：火车落地缓冲 2 小时（飞机 3 小时）——首个观光
    # ≥ 落地 11:17+120 = 13:17（旧 150 分钟口径的 13:47 作废）
    assert seq[0] == ("甲", dtime(13, 17))  # 首个空档（高铁 11:17+120min 地板）
    assert seq[1] == ("乙", dtime(14, 47))  # 甲+30 腿游标
    assert seq[2] == ("夜游", dtime(17, 17))  # pinned 锚点
    # 2026-11-07 开场闸 16:00（大点 15:30 带）：乙 120min 14:47 起 ≤15:30 合法，
    # 17:17 收尾贴夜游腿垫；丙 90min 只能接 17:17 之后 → 越日终留空。
    untimed = [v.name for v in visits if v.start_time is None]
    assert untimed == ["丙"]


# --- POST /plan/{id}/items/{item_id}/retime（2026-10-24 点时间戳改时间）-----


def test_retime_sets_anchor_and_resequences_day():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    store = app.dependency_overrides[get_plan_sessions]()
    session = store.get(sid, device_id="device-1")
    # 08:00 火车闸（2026-11-03）：day1 落地后只剩半个下午，锚点改挂
    # 无转场的 day2。
    _append_visit(session, 2, "v4", "河坊街", 16, 0, 60)
    resp = client.post(
        f"/api/v1/plan/{sid}/items/v4/retime",
        json={"start_time": "13:30"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    v4 = _visit(data, "河坊街")
    assert v4["start_time"] == "13:30:00"
    assert v4["end_time"] == "14:30:00"
    visits = _day_visits(data, 2)
    starts = [v["start_time"] for v in visits if v["start_time"]]
    assert starts == sorted(starts)  # 当天展示顺序=时间顺序
    assert all(v["start_time"] for v in visits)  # 其余景点全部重排出时间


def test_retime_on_pinned_allowed():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid, vid = body["session_id"], _visit(body, "西湖")["item_id"]
    pinned = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/pin",
        json={"pinned": True},
        headers=DEVICE_HEADERS,
    )
    assert pinned.status_code == 200
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/retime",
        json={"start_time": "13:30"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    v1 = _visit(resp.json(), "西湖")
    assert v1["start_time"] == "13:30:00"
    assert v1["pinned"] is True


def test_retime_guard_chain_400_404():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    resp = client.post(
        f"/api/v1/plan/{sid}/items/v1/retime", json={"start_time": "13:30"}
    )
    assert resp.status_code == 400
    assert resp.json() == {"detail": "missing_device_id"}
    resp = client.post(
        "/api/v1/plan/no-such/items/v1/retime",
        json={"start_time": "13:30"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "session_not_found"}
    resp = client.post(
        f"/api/v1/plan/{sid}/items/v_none/retime",
        json={"start_time": "13:30"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "item_not_found"}


# --- POST /plan/{id}/items/{item_id}/duration（2026-11-16 编辑面板改时长）---


def _hm(ts: str) -> datetime:
    return datetime.strptime(ts, "%H:%M:%S")


def test_duration_sets_length_and_resequences_day():
    """2026-11-16 用户拍板「site edit button should able to change duration
    in addition to site name」：改时长保留开始时刻、结束=开始+新时长，当天
    其余景点按序游标重排且全部有时间。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    v = _visit(body, "雷峰塔")
    vid, start0 = v["item_id"], v["start_time"]
    assert start0  # 兜底排时给过时刻
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/duration",
        json={"minutes": 150},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    got = _visit(data, "雷峰塔")
    assert got["duration_minutes"] == 150
    assert got["start_time"] == start0  # 改时长不动起点
    assert _hm(got["end_time"]) == _hm(start0) + timedelta(minutes=150)
    day2 = _day_visits(data, 2)
    starts = [x["start_time"] for x in day2 if x["start_time"]]
    assert starts == sorted(starts)  # 展示顺序=时间顺序
    assert all(x["start_time"] for x in day2)  # 其余景点重排出时间
    # 回复里带人话摘要（用户改完知道改成了多少）
    assert "150" in data["reply"]


def test_duration_guard_chain_and_locked_slots():
    """改时长端点护栏：设备/会话/条目 400-404 链、越界 422、系统骨架 422。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    vid = _visit(body, "西湖")["item_id"]
    resp = client.post(f"/api/v1/plan/{sid}/items/{vid}/duration", json={"minutes": 90})
    assert resp.status_code == 400
    assert resp.json() == {"detail": "missing_device_id"}
    resp = client.post(
        "/api/v1/plan/no-such/items/v1/duration",
        json={"minutes": 90},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "session_not_found"}
    resp = client.post(
        f"/api/v1/plan/{sid}/items/v_none/duration",
        json={"minutes": 90},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "item_not_found"}
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/duration",
        json={"minutes": 5},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 422  # 15–720 闸
    # 系统餐位是骨架（时长由规则算）：不允许手改
    meal = next(
        i
        for d in body["plan"]["days"]
        for i in d["items"]
        if i.get("item_id", "").startswith("food-lunch-ph")
    )
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{meal['item_id']}/duration",
        json={"minutes": 60},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 422
    assert resp.json() == {"detail": "duration_locked"}


def test_duration_refreshes_legs_and_persists():
    """改时长后实测腿必须刷新（与 pin/retime 同款），且新时长落会话。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    calls: list[str] = []

    async def _spy(session, **_kw) -> None:
        calls.append("refresh")

    agent.refresh_legs = _spy  # type: ignore[method-assign]
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    vid = _visit(body, "西湖")["item_id"]
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/duration",
        json={"minutes": 120},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    assert calls == ["refresh"]
    session = _session(client, agent, sid)
    card = next(
        i
        for d in session.plan.days
        for i in d.items
        if getattr(i, "item_id", None) == vid
    )
    assert card.duration_minutes == 120


def test_duration_pushes_pinned_follower_instead_of_overlapping():
    """2026-11-16 用户「WHEN DURATION IS UPDATED, FOLLOWING SITES DOES NOT
    HAVE CARD TIME AUTO ADJUSTED」：必去心愿卡都带 pin，旧实现清空重排时
    跳过钉住件 → 延长后的卡直接压住下一站。现在按时间链把被压住的钉住件
    顺延（钉住标记保留），并在假设标注里写清顺延到几点。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    session = _session(client, agent, sid)
    day2 = next(d for d in session.plan.days if d.day == 2)
    day2.items = [i for i in day2.items if not isinstance(i, VisitItem)] + [
        VisitItem(
            item_id="a1",
            name="甲",
            city="杭州",
            day=2,
            start_time=time(9, 0),
            end_time=time(11, 0),
            duration_minutes=120,
        ),
        VisitItem(
            item_id="a2",
            name="乙",
            city="杭州",
            day=2,
            pinned=True,
            start_time=time(11, 30),
            end_time=time(13, 0),
            duration_minutes=90,
        ),
    ]
    resp = client.post(
        f"/api/v1/plan/{sid}/items/a1/duration",
        json={"minutes": 180},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    jia = _visit(data, "甲")
    assert jia["end_time"] == "12:00:00"
    yi = _visit(data, "乙")
    assert _hm(yi["start_time"]) >= _hm(jia["end_time"])  # 不再重叠
    assert _hm(yi["start_time"]) > _hm("11:30:00")  # 真的顺延了
    assert _hm(yi["end_time"]) - _hm(yi["start_time"]) == timedelta(minutes=90)
    assert yi["pinned"] is True
    assert any("顺延" in a for a in data["plan"]["assumptions"])


def test_duration_leaves_non_conflicting_followers_alone():
    """不冲突的后续卡保持原时刻：旧实现清空后整体紧排，会把 15:00 的下一站
    拉回到前一站后面（实测 15:36 → 14:36）。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    session = _session(client, agent, sid)
    day2 = next(d for d in session.plan.days if d.day == 2)
    day2.items = [i for i in day2.items if not isinstance(i, VisitItem)] + [
        VisitItem(
            item_id="a1",
            name="甲",
            city="杭州",
            day=2,
            start_time=time(9, 0),
            end_time=time(10, 0),
            duration_minutes=60,
        ),
        VisitItem(
            item_id="a2",
            name="乙",
            city="杭州",
            day=2,
            start_time=time(15, 0),
            end_time=time(16, 0),
            duration_minutes=60,
        ),
    ]
    resp = client.post(
        f"/api/v1/plan/{sid}/items/a1/duration",
        json={"minutes": 90},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert _visit(data, "甲")["end_time"] == "10:30:00"
    yi = _visit(data, "乙")
    assert yi["start_time"] == "15:00:00"  # 有空隙就不动
    assert yi["end_time"] == "16:00:00"


def test_duration_overflow_discloses_dropped_card():
    """加长把当天后段挤出去：卡不许悄悄消失——回复与假设标注写「已转为想去」
    （出站层把无时刻参访卡撤成 chip），被撤的卡进 plan.unplaced。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    session = _session(client, agent, sid)
    day2 = next(d for d in session.plan.days if d.day == 2)
    # 固定形状：甲 09:00-10:00（60），乙 11:00-16:00（300）；餐/酒店骨架保留
    day2.items = [i for i in day2.items if not isinstance(i, VisitItem)] + [
        VisitItem(
            item_id="a1",
            name="甲",
            city="杭州",
            day=2,
            start_time=time(9, 0),
            end_time=time(10, 0),
            duration_minutes=60,
        ),
        VisitItem(
            item_id="a2",
            name="乙",
            city="杭州",
            day=2,
            start_time=time(11, 0),
            end_time=time(16, 0),
            duration_minutes=300,
        ),
    ]
    resp = client.post(
        f"/api/v1/plan/{sid}/items/a1/duration",
        json={"minutes": 540},  # 甲 09:00-18:00，乙 300' 当天再排不下
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "乙" in data["reply"] and "排不下" in data["reply"]
    assert any("排不下" in a for a in data["plan"]["assumptions"])
    unplaced = [u.get("name") for u in data["plan"].get("unplaced") or []]
    assert "乙" in unplaced
    assert _visit(data, "甲")["duration_minutes"] == 540


# --- 条目变更触发实测腿刷新（用户拍板 2026-10-28）--------------------------


class _FakeWalkingAmap:
    """Only walking_route; every other amap surface degrades like None."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self._n = 0

    async def walking_route(
        self, origin: str, destination: str, origin_id=None, destination_id=None
    ):
        self.calls.append((origin, destination))
        return {"distance_m": 1200, "duration_s": 900, "steps": [], "polyline": []}

    async def search_poi(self, name: str, city=None):
        self._n += 1
        return [
            {
                "source": "baidu",
                "source_poi_id": f"uid-{self._n}",
                "name": name,
                "city": city or "上海",
                "category": "景点",
                "address": "",
                "location": {"lon": 121.4 + 0.01 * self._n, "lat": 31.2},
            }
        ]


def test_item_mutations_trigger_leg_refresh():
    """pin/retime/move/delete 每个条目变更端点都必须调用 refresh_legs。"""
    agent = PlanningAgent(StubAdapter([V0_JSON] * 4))
    calls: list[str] = []

    async def _spy(session, **_kw) -> None:
        calls.append("refresh")

    agent.refresh_legs = _spy  # type: ignore[method-assign]
    client = client_for(agent)
    prefs = {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}

    def new_session():
        b = start(client, prefs).json()
        return b["session_id"], _visit(b, "西湖")["item_id"]

    sid, vid = new_session()
    assert (
        client.post(
            f"/api/v1/plan/{sid}/items/{vid}/pin",
            json={"pinned": True},
            headers=DEVICE_HEADERS,
        ).status_code
        == 200
    )
    sid, vid = new_session()
    assert (
        client.post(
            f"/api/v1/plan/{sid}/items/{vid}/retime",
            json={"start_time": "09:00"},
            headers=DEVICE_HEADERS,
        ).status_code
        == 200
    )
    sid, vid = new_session()
    assert (
        client.post(
            f"/api/v1/plan/{sid}/items/{vid}/move",
            json={"day": 2, "after_item_id": None},
            headers=DEVICE_HEADERS,
        ).status_code
        == 200
    )
    sid, vid = new_session()
    assert (
        client.post(
            f"/api/v1/plan/{sid}/items/{vid}/delete", headers=DEVICE_HEADERS
        ).status_code
        == 200
    )
    assert len(calls) == 4


def test_refresh_legs_measures_new_pairs_after_move():
    """移动产生的新同日相邻对在响应里就带高德实测腿（leg_source=amap）。"""
    from app.services.itinerary.models import GeoPoint

    agent = PlanningAgent(StubAdapter([V0_JSON]))
    fake = _FakeWalkingAmap()
    agent._amap = fake  # type: ignore[assignment]
    app = make_app(agent)
    client = TestClient(app)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    store = app.dependency_overrides[get_plan_sessions]()
    session = store.get(sid, device_id="device-1")
    assert session is not None and session.plan is not None
    n = 0
    for day in session.plan.days:
        for it in day.items:
            if isinstance(it, VisitItem) and it.location is None:
                it.location = GeoPoint(lon=120.15 + 0.05 * n, lat=30.25)
                n += 1
    store.save(session)

    vid = _visit(body, "西湖")["item_id"]
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/move",
        json={"day": 2, "after_item_id": None},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    assert fake.calls, "new same-day pair must be measured via amap"
    visits = [
        i for d in resp.json()["plan"]["days"] for i in d["items"] if "mode" not in i
    ]
    measured = [v for v in visits if v.get("leg_source") == "amap"]
    assert measured, "the new pair must carry a measured leg"
    assert measured[0]["distance_to_next_km"] == 1.2
    assert measured[0]["next_walk_minutes"] == 15


def test_refresh_legs_backfills_missing_locations():
    """旧行程条目缺坐标（loc=None）→ 变更时先回填坐标再实测腿。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    fake = _FakeWalkingAmap()
    agent._amap = fake  # type: ignore[assignment]
    app = make_app(agent)
    client = TestClient(app)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    vid = _visit(body, "西湖")["item_id"]
    # 前置：强制清空坐标模拟旧行程（生成期可能已回填）；days=2 时 day2
    # 是 17:00 返程日——离城日上午闸（2026-11-03）下两点都须正午闸前
    # 收尾才能成对实测；V0 西湖已缩 75' 轻点（2026-11-04 大点闸），此处
    # 再压 60' 保险让 pair 挤进同一晨窗。
    store = app.dependency_overrides[get_plan_sessions]()
    session = store.get(sid, device_id="device-1")
    assert session is not None and session.plan is not None
    for day in session.plan.days:
        for it in day.items:
            if isinstance(it, VisitItem):
                it.location = None
                if it.item_id == vid:
                    it.duration_minutes = 60
    store.save(session)

    resp = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/move",
        json={"day": 2, "after_item_id": None},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    visits = [
        i
        for d in resp.json()["plan"]["days"]
        for i in d["items"]
        if "mode" not in i
        # 午饭占位件无 POI 可回填（设计上不烧配额，2026-10-31）；酒店
        # 入住卡/每晚酒店卡/次日晨卡同理（2026-11-01/11-07/11-13）
        and not str(i.get("item_id", "")).startswith("food-lunch-ph")
        and not str(i.get("item_id", "")).startswith("food-dinner-ph")
        and not str(i.get("item_id", "")).startswith("hotel-checkin")
        and not str(i.get("item_id", "")).startswith("hotel-night")
        and not str(i.get("item_id", "")).startswith("hotel-morning")
        and not str(i.get("item_id", "")).startswith("leg-bridge-")
    ]
    assert visits and all(v.get("location") for v in visits), (
        "backfill must fill coordinates for every missing item"
    )
    measured = [v for v in visits if v.get("leg_source") == "amap"]
    assert measured, "backfilled pair must carry a measured leg"


def test_get_plan_session_returns_refreshed_plan():
    """GET /plan/{id}：读路径也跑实测腿刷新——刷新页面即有距离/步行。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    fake = _FakeWalkingAmap()
    agent._amap = fake  # type: ignore[assignment]
    app = make_app(agent)
    client = TestClient(app)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    # 前置：强制清空坐标模拟旧行程
    store = app.dependency_overrides[get_plan_sessions]()
    session = store.get(sid, device_id="device-1")
    assert session is not None and session.plan is not None
    for day in session.plan.days:
        for it in day.items:
            if isinstance(it, VisitItem):
                it.location = None
    store.save(session)

    resp = client.get(f"/api/v1/plan/{sid}", headers=DEVICE_HEADERS)
    assert resp.status_code == 200
    data = resp.json()
    assert data["state"] == "ready" and data["plan"]["days"]
    visits = [
        i
        for d in data["plan"]["days"]
        for i in d["items"]
        if "mode" not in i
        # 午饭占位件无 POI 可回填（设计上不烧配额，2026-10-31）；酒店
        # 入住卡/每晚酒店卡/次日晨卡同理（2026-11-01/11-07/11-13）
        and not str(i.get("item_id", "")).startswith("food-lunch-ph")
        and not str(i.get("item_id", "")).startswith("food-dinner-ph")
        and not str(i.get("item_id", "")).startswith("hotel-checkin")
        and not str(i.get("item_id", "")).startswith("hotel-night")
        and not str(i.get("item_id", "")).startswith("hotel-morning")
        and not str(i.get("item_id", "")).startswith("leg-bridge-")
    ]
    assert visits and all(v.get("location") for v in visits), (
        "GET must backfill missing coordinates"
    )


def test_get_plan_session_guards():
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    assert client.get("/api/v1/plan/no-such", headers=DEVICE_HEADERS).status_code == 404
    assert client.get("/api/v1/plan/x").status_code == 400


@pytest.fixture(autouse=True)
def _llm_select_mode():
    """本文件守护 LLM 选点（备用模式）语义；算法主路径见 test_algo_v0.py。"""
    os.environ["PLAN_SELECT_MODE"] = "llm"
    yield
    os.environ.pop("PLAN_SELECT_MODE", None)


# --- POST /plan/{id}/items/{item_id}/replace（2026-11-01 换景点：名字
# --- 可编辑，关键字去库里匹配；无匹配由 H5 引导留空）-----------------------


REPLACE_CAND = {
    "source_poi_id": "ct_杭州_9",
    "name": "灵隐寺",
    "city": "杭州市",
    "category": "attraction",
    "address": "法云弄1号",
    "opening_hours": "07:00-18:00",
    "name_en": "Lingyin Temple",
    "address_en": None,
    "intro_en": None,
    "opening_hours_en": None,
    "best_visit_time": "morning",
    "booking_url": None,
    "rain_ok": "yes",
    "rating": 4.7,
    "tags": ["4a"],
    # 75'（2026-11-04 大点闸 >80min 最晚 15:30 开场）：day1 落点位 15:44
    # 档容不下 120'——换入点须同尺寸才留得下（下方断言同步 75）。
    "suggested_duration_min": 75,
    "reservation_required": None,
    "reservation_advance_days": None,
    "location": (120.0972, 30.2414),
    "source": "4a",
}

# 2026-11-07 熊猫谷案：库真身行（amap，都江堰玉堂，距基地 ~58km）
PANDA_VALLEY_CAND = {
    "source_poi_id": "amap_cd_panda_valley",
    "name": "熊猫谷",
    "city": "成都市",
    "category": "attraction",
    "address": "四川省成都市都江堰市玉堂街道",
    "opening_hours": "08:00-17:00",
    "name_en": "Dujiangyan Panda Valley",
    "address_en": None,
    "intro_en": None,
    "opening_hours_en": None,
    "best_visit_time": "morning",
    "booking_url": None,
    "rain_ok": "yes",
    "rating": 4.5,
    "tags": ["intl"],
    "suggested_duration_min": 120,
    "reservation_required": None,
    "reservation_advance_days": None,
    "location": (103.59896, 30.96554),
    "source": "amap",
}


class StubReplaceStore:
    """candidate_by_name 桩：名字→候选，未命中 None。start 路径的其它
    库读方法给空实现（本文件其余用例 poi_details=None 不走库）。"""

    def __init__(self, mapping: dict | None = None) -> None:
        self.mapping = mapping or {}
        self.calls: list = []

    def candidate_by_name(self, city, name):
        self.calls.append((city, name))
        return self.mapping.get(name)

    def db_degraded(self):
        return False

    def get(self, source_poi_id):
        return None

    def upsert(self, *a, **k):
        return None

    def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
        return []

    def search_keyword(self, city, tokens, *, limit=5):
        return []

    def get_by_name(self, city, name):
        return None


def test_replace_swaps_item_in_place_and_retimes_day():
    store = StubReplaceStore({"灵隐寺": REPLACE_CAND})
    agent = PlanningAgent(StubAdapter([V0_JSON]), poi_details=store)
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    vid = _visit(body, "西湖")["item_id"]
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/replace",
        json={"name": "灵隐寺"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    data = resp.json()
    new = _visit(data, "灵隐寺")
    assert new["day"] == 1  # 原位：同天
    assert new["item_id"] != vid  # 新条目新 id
    assert new["poi_id"] == "ct_杭州_9"
    assert new["duration_minutes"] == 75
    assert new["location"]["lon"] == pytest.approx(120.0972)
    with pytest.raises(StopIteration):
        _visit(data, "西湖")  # 旧点不再出现
    assert store.calls == [("杭州", "灵隐寺")]  # 按条目所在城收窄
    slots = [(v["start_time"], v["end_time"]) for v in _day_visits(data, 1)]
    assert slots and all(s[0] and s[1] for s in slots)  # 当天时链完整


def test_replace_no_match_422():
    agent = PlanningAgent(StubAdapter([V0_JSON]), poi_details=StubReplaceStore())
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    vid = _visit(body, "西湖")["item_id"]
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/replace",
        json={"name": "库里没有的点"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 422
    assert resp.json() == {"detail": "no_match"}


def test_replace_duplicate_in_plan_422():
    cand = dict(REPLACE_CAND, name="雷峰塔", source_poi_id="ct_杭州_2")
    agent = PlanningAgent(
        StubAdapter([V0_JSON]), poi_details=StubReplaceStore({"雷峰塔": cand})
    )
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    vid = _visit(body, "西湖")["item_id"]
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/replace",
        json={"name": "雷峰塔"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 422
    assert resp.json() == {"detail": "duplicate_in_plan"}


def _panda_session():
    """成都日：基地+文殊院/剧院 真身坐标（替代组用例共用）。"""
    from app.services.agent.plan import PlanSession
    from app.services.itinerary.models import (
        DayPlan,
        GeoPoint,
        ItineraryPlan,
        VisitItem,
    )

    base = VisitItem(
        item_id="v1",
        name="成都大熊猫繁育研究基地",
        poi_id="amap:成都:熊猫基地",
        category="sight",
        city="成都",
        location=GeoPoint(lon=104.13953, lat=30.73945),
        day=1,
        duration_minutes=90,
    )
    other = VisitItem(
        item_id="v2",
        name="文殊院",
        poi_id="amap:成都:文殊院",
        category="sight",
        city="成都",
        location=GeoPoint(lon=104.0676, lat=30.6710),
        day=1,
        duration_minutes=60,
    )
    session = PlanSession(
        session_id="s-panda",
        device_id="device-1",
        plan=ItineraryPlan(
            itinerary_id="it-panda",
            cities=["成都"],
            days=[DayPlan(day=1, base_city="成都", items=[base, other])],
        ),
    )
    return session


def test_replace_substitute_of_planned_site_blocked():
    """2026-11-07 拍板「已经排熊猫基地，就不要排熊猫谷了」：行程已有
    基地时，给其它条目换入熊猫谷 = 同体验替代组撞 duplicate_in_plan
    （谷距基地 ~58km，旧查重 _same_site 名字互含拦不住）。换基地本人
    的正当替换不受影响（others 不含被换条目，见下方重排用例）。"""
    import asyncio

    store = StubReplaceStore({"熊猫谷": PANDA_VALLEY_CAND})
    agent = PlanningAgent(StubAdapter([]), poi_details=store)
    session = _panda_session()
    with pytest.raises(ValueError) as ei:
        asyncio.run(agent.replace_item(session, "v2", name="熊猫谷"))
    assert str(ei.value) == "duplicate_in_plan"
    # 行程未被改动
    names = [str(i.name) for i in session.plan.days[0].items]
    assert names == ["成都大熊猫繁育研究基地", "文殊院"]


def test_replace_far_swap_reorders_day_by_distance():
    """2026-11-07 拍板「熊猫谷替换熊猫基地」：换入点距原点位 ~58km，
    当天插入式重排按距离聚合（与 LNS _retime_trial 同口径，pinned/餐锚
    不动），并把重排写进变更摘要。列表序故意把近谷的离堆公园（~7km）
    压在队尾、58km 外的文殊院放中间——重排后离堆必须被聚到谷旁边，
    文殊院按距离让位其后。换入近点（<3km）不触发重排（近点用例见
    replace 原位套件）。"""
    import asyncio

    from app.services.itinerary.models import GeoPoint, VisitItem

    near_valley = PANDA_VALLEY_CAND  # 58km 触发重排
    store = StubReplaceStore({"熊猫谷": near_valley})
    agent = PlanningAgent(StubAdapter([]), poi_details=store)
    session = _panda_session()
    # 邻居不用熊猫苑（谷↔苑互为替代会被新闸拦下=规则生效）：
    # day1 = [基地(将换), 文殊院(城区,游时压短留闸余量), 离堆公园(近谷)]
    day = session.plan.days[0]
    day.items[1] = VisitItem(
        item_id="v2",
        name="文殊院",
        poi_id="amap:成都:文殊院",
        category="sight",
        city="成都",
        location=GeoPoint(lon=104.0676, lat=30.6710),
        day=1,
        duration_minutes=30,
    )
    duidui = VisitItem(
        item_id="v3",
        name="离堆公园",
        poi_id="amap:成都:离堆公园",
        category="sight",
        city="成都",
        location=GeoPoint(lon=103.6172, lat=31.0032),
        day=1,
        duration_minutes=75,
    )
    day.items.append(duidui)
    report, summary, notes = asyncio.run(
        agent.replace_item(session, "v1", name="熊猫谷")
    )
    # replace 走深拷贝（session.plan 换新对象），断言前重新取日
    day = session.plan.days[0]
    names = [str(i.name) for i in day.items]
    assert names == ["熊猫谷", "离堆公园", "文殊院"]  # 距离聚合：谷↔离堆相邻
    visits = [
        i for i in day.items if not str(getattr(i, "item_id", "")).startswith("food")
    ]
    assert all(v.start_time and v.end_time for v in visits)  # 时链完整
    assert any("按距离重新排列" in s for s in summary.change_summary)
    assert report.ok


def test_replace_near_swap_keeps_list_order():
    """同商圈换位（<3km）：不触发插入式重排，保持用户列表序（原位换入
    套件同款）。宽窄巷子↔人民公园 ~1.6km。"""
    import asyncio

    from app.services.agent.plan import PlanSession
    from app.services.itinerary.models import (
        DayPlan,
        GeoPoint,
        ItineraryPlan,
        VisitItem,
    )

    cand = {
        "source_poi_id": "amap_cd_kuanzhai",
        "name": "宽窄巷子",
        "city": "成都市",
        "category": "attraction",
        "opening_hours": "全天",
        "name_en": "Kuanzhai Alley",
        "address_en": None,
        "intro_en": None,
        "opening_hours_en": None,
        "best_visit_time": "any",
        "booking_url": None,
        "rain_ok": "yes",
        "rating": 4.4,
        "tags": [],
        "suggested_duration_min": 90,
        "reservation_required": None,
        "reservation_advance_days": None,
        "location": (104.0532, 30.6697),
        "source": "amap",
    }
    store = StubReplaceStore({"宽窄巷子": cand})
    agent = PlanningAgent(StubAdapter([]), poi_details=store)
    items = [
        VisitItem(
            item_id="v1",
            name="人民公园",
            poi_id="amap:成都:人民公园",
            category="sight",
            city="成都",
            location=GeoPoint(lon=104.0568, lat=30.6636),
            day=1,
            duration_minutes=60,
        ),
        VisitItem(
            item_id="v2",
            name="文殊院",
            poi_id="amap:成都:文殊院",
            category="sight",
            city="成都",
            location=GeoPoint(lon=104.0676, lat=30.6710),
            day=1,
            duration_minutes=60,
        ),
    ]
    session = PlanSession(
        session_id="s-near",
        device_id="device-1",
        plan=ItineraryPlan(
            itinerary_id="it-near",
            cities=["成都"],
            days=[DayPlan(day=1, base_city="成都", items=items)],
        ),
    )
    report, summary, _notes = asyncio.run(
        agent.replace_item(session, "v1", name="宽窄巷子")
    )
    names = [str(i.name) for i in session.plan.days[0].items]
    assert names == ["宽窄巷子", "文殊院"]  # 原位：列表序不动
    assert not any("按距离重新排列" in s for s in summary.change_summary)
    assert report.ok


def test_replace_meal_slot_locked_422():
    agent = PlanningAgent(
        StubAdapter([V0_JSON]),
        poi_details=StubReplaceStore({"灵隐寺": REPLACE_CAND}),
    )
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    meals = [
        i
        for d in body["plan"]["days"]
        for i in d["items"]
        if str(i.get("item_id", "")).startswith("food-lunch-ph")
    ]
    assert meals  # 前置：午餐占位存在
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{meals[0]['item_id']}/replace",
        json={"name": "灵隐寺"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 422
    assert resp.json() == {"detail": "meal_slot_locked"}


def test_replace_pinned_item_allowed_and_fresh_unpinned():
    store = StubReplaceStore({"灵隐寺": REPLACE_CAND})
    agent = PlanningAgent(StubAdapter([V0_JSON]), poi_details=store)
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    vid = _visit(body, "西湖")["item_id"]
    assert (
        client.post(
            f"/api/v1/plan/{sid}/items/{vid}/pin",
            json={"pinned": True},
            headers=DEVICE_HEADERS,
        ).status_code
        == 200
    )
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/replace",
        json={"name": "灵隐寺"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200  # 用户显式动作最高优先（同 retime）
    new = _visit(resp.json(), "灵隐寺")
    assert new["pinned"] is False  # 新点不继承钉（用户可再钉）


def test_replace_guard_chain_400_404_422():
    agent = PlanningAgent(
        StubAdapter([V0_JSON]),
        poi_details=StubReplaceStore({"灵隐寺": REPLACE_CAND}),
    )
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    assert (
        client.post(
            f"/api/v1/plan/{sid}/items/v1/replace", json={"name": "灵隐寺"}
        ).status_code
        == 400
    )  # 缺 X-Device-ID
    assert (
        client.post(
            "/api/v1/plan/no-such/items/v1/replace",
            json={"name": "灵隐寺"},
            headers=DEVICE_HEADERS,
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/plan/{sid}/items/v_none/replace",
            json={"name": "灵隐寺"},
            headers=DEVICE_HEADERS,
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/plan/{sid}/items/v1/replace",
            json={"name": ""},
            headers=DEVICE_HEADERS,
        ).status_code
        == 422
    )


# --- POST /plan/{id}/items/{id}/set-hotel（2026-11-07 每晚酒店卡）----------


class _StubHotelChainClient:
    vendor = "stub"  # 独立 vendor 名：不碰共享配额闩（_SEARCH_LATCH）

    def __init__(self, hits=None):
        self._hits = (
            hits
            if hits is not None
            else [
                {
                    "source": "amap",
                    "source_poi_id": "B0H1",
                    "name": "全季酒店（西湖店）",
                    "city": "杭州",
                    "category": "住宿服务:酒店宾馆",
                    "address": "西湖区龙井路1号",
                    "location": {"lon": 120.13, "lat": 30.24},
                    "opening_hours": None,
                    "rating": "4.6",
                }
            ]
        )

    async def search_poi(self, keywords, *, city=None, page=1):
        return self._hits


def _hotel_session_app(chain=None):
    """直接造带夜卡的 ready 会话（不经 v0 build——最小隔离面）。"""
    from datetime import time as dtime

    agent = PlanningAgent(StubAdapter([]))
    app = make_app(agent)
    app.dependency_overrides[get_settings] = lambda: Settings(
        llm_backend="mock", amap_api_key="k", map_provider="amap"
    )
    app.dependency_overrides[get_search_chain] = lambda: (
        chain if chain is not None else []
    )
    store = app.dependency_overrides[get_plan_sessions]()
    night = VisitItem(
        item_id="hotel-night-d1",
        name="🏨 回酒店·夜间休息",
        category="hotel",
        city="杭州",
        day=1,
        start_time=dtime(20, 0),
        end_time=dtime(21, 0),
        duration_minutes=60,
        soft_pin=True,
    )
    visit = VisitItem(item_id="v1", name="西湖", category="sight", city="杭州", day=1)
    # 2026-11-13 每天出发点=HOTEL：次日晨卡与已排首站（set-hotel 双向同步面）
    morning = VisitItem(
        item_id="hotel-morning-d2",
        name="🏨 从酒店出发（今日起点）",
        category="hotel",
        city="杭州",
        day=2,
        start_time=dtime(8, 0),
        end_time=dtime(8, 30),
        duration_minutes=30,
        soft_pin=True,
    )
    visit2 = VisitItem(
        item_id="v2",
        name="灵隐寺",
        category="sight",
        city="杭州",
        day=2,
        start_time=dtime(9, 0),
        end_time=dtime(11, 0),
        duration_minutes=120,
        location=GeoPoint(lon=120.10, lat=30.24),
    )
    store.save(
        PlanSession(
            session_id="s-hotel",
            device_id="device-1",
            state="ready",
            plan=ItineraryPlan(
                itinerary_id="it-h",
                cities=["杭州"],
                days=[
                    DayPlan(day=1, base_city="杭州", items=[visit, night]),
                    DayPlan(day=2, base_city="杭州", items=[morning, visit2]),
                ],
            ),
        )
    )
    return app


def _hotel_item(body, item_id):
    return next(
        i
        for d in body["plan"]["days"]
        for i in d["items"]
        if i.get("item_id") == item_id
    )


def _night_item(body):
    return next(
        i
        for d in body["plan"]["days"]
        for i in d["items"]
        if i.get("item_id") == "hotel-night-d1"
    )


def test_set_hotel_writes_verified_fields_with_coords():
    app = _hotel_session_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/plan/s-hotel/items/hotel-night-d1/set-hotel",
            json={
                "name": "酒店甲",
                "source_poi_id": "B0X",
                "address": "甲路1号",
                "opening_hours": "全天",
                "lon": 120.1,
                "lat": 30.2,
            },
            headers=DEVICE_HEADERS,
        )
    assert resp.status_code == 200
    data = resp.json()
    card = _night_item(data)
    assert card["name"] == "酒店甲"
    assert card["address"] == "甲路1号"
    assert card["opening_hours"] == "全天"
    assert card["poi_id"] == "B0X"
    assert card["location"] == {"lon": 120.1, "lat": 30.2}
    assert "酒店甲" in data["reply"] and "甲路1号" in data["reply"]


def test_set_hotel_server_verifies_when_coords_missing():
    app = _hotel_session_app(chain=[_StubHotelChainClient()])
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/plan/s-hotel/items/hotel-night-d1/set-hotel",
            json={"name": "全季"},
            headers=DEVICE_HEADERS,
        )
    assert resp.status_code == 200
    card = _night_item(resp.json())
    assert card["name"] == "全季酒店（西湖店）"
    assert card["address"] == "西湖区龙井路1号"
    assert card["poi_id"] == "B0H1"
    assert card["location"] == {"lon": 120.13, "lat": 30.24}


def test_set_hotel_no_match_422():
    app = _hotel_session_app(chain=[_StubHotelChainClient(hits=[])])
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/plan/s-hotel/items/hotel-night-d1/set-hotel",
            json={"name": "不存在的酒店"},
            headers=DEVICE_HEADERS,
        )
    assert resp.status_code == 422
    assert resp.json() == {"detail": "no_match"}


def test_set_hotel_not_hotel_slot_422():
    app = _hotel_session_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/plan/s-hotel/items/v1/set-hotel",
            json={"name": "酒店甲", "lon": 120.1, "lat": 30.2},
            headers=DEVICE_HEADERS,
        )
    assert resp.status_code == 422
    assert resp.json() == {"detail": "not_hotel_slot"}


def test_set_hotel_guard_chain_400_404():
    app = _hotel_session_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/plan/s-hotel/items/hotel-night-d1/set-hotel",
            json={"name": "酒店甲"},
        )
        assert resp.status_code == 400
        assert resp.json() == {"detail": "missing_device_id"}
        resp = client.post(
            "/api/v1/plan/no-such/items/hotel-night-d1/set-hotel",
            json={"name": "酒店甲"},
            headers=DEVICE_HEADERS,
        )
        assert resp.status_code == 404
        assert resp.json() == {"detail": "session_not_found"}
        resp = client.post(
            "/api/v1/plan/s-hotel/items/v_none/set-hotel",
            json={"name": "酒店甲"},
            headers=DEVICE_HEADERS,
        )
        assert resp.status_code == 404
        assert resp.json() == {"detail": "item_not_found"}


# --- 每天出发点=HOTEL（2026-11-13）：夜卡 set-hotel 双向同步晨卡 ------------


def test_set_hotel_syncs_next_morning_card():
    """夜卡写入已验证酒店 → 次日晨卡继承名称/地址/坐标（同一段住宿）。"""
    app = _hotel_session_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/plan/s-hotel/items/hotel-night-d1/set-hotel",
            json={
                "name": "酒店甲",
                "source_poi_id": "B0X",
                "address": "甲路1号",
                "lon": 120.10,
                "lat": 30.24,
            },
            headers=DEVICE_HEADERS,
        )
    assert resp.status_code == 200
    data = resp.json()
    night = _hotel_item(data, "hotel-night-d1")
    morning = _hotel_item(data, "hotel-morning-d2")
    assert night["name"] == "酒店甲"
    assert morning["name"] == "🏨 从酒店出发（酒店甲）"
    assert morning["address"] == "甲路1号"
    assert morning["poi_id"] == "B0X"
    assert morning["location"] == {"lon": 120.10, "lat": 30.24}


def test_set_hotel_from_morning_syncs_previous_night():
    """晨卡 ✏️ 写入酒店 → 前一晚夜卡同步店名/坐标（反向一致）。"""
    app = _hotel_session_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/plan/s-hotel/items/hotel-morning-d2/set-hotel",
            json={
                "name": "酒店乙",
                "source_poi_id": "B0Y",
                "address": "乙路2号",
                "lon": 120.10,
                "lat": 30.24,
            },
            headers=DEVICE_HEADERS,
        )
    assert resp.status_code == 200
    data = resp.json()
    night = _hotel_item(data, "hotel-night-d1")
    morning = _hotel_item(data, "hotel-morning-d2")
    assert night["name"] == "酒店乙"
    assert night["address"] == "乙路2号"
    assert night["poi_id"] == "B0Y"
    assert morning["name"] == "🏨 从酒店出发（酒店乙）"
    assert morning["location"] == {"lon": 120.10, "lat": 30.24}


def _hotel_stay_app():
    """3 晚同城住宿（夜卡 d1/d2/d3 + 晨卡 d2/d3/d4）：整段铺开面。"""
    from datetime import time as dtime

    agent = PlanningAgent(StubAdapter([]))
    app = make_app(agent)
    app.dependency_overrides[get_settings] = lambda: Settings(
        llm_backend="mock", amap_api_key="k", map_provider="amap"
    )
    app.dependency_overrides[get_search_chain] = lambda: []
    store = app.dependency_overrides[get_plan_sessions]()
    days = []
    for no in (1, 2, 3):
        items = []
        if no > 1:
            items.append(
                VisitItem(
                    item_id=f"hotel-morning-d{no}",
                    name="🏨 从酒店出发（今日起点）",
                    category="hotel",
                    city="杭州",
                    day=no,
                    start_time=dtime(8, 0),
                    end_time=dtime(8, 30),
                    duration_minutes=30,
                    soft_pin=True,
                )
            )
        items.append(
            VisitItem(
                item_id=f"v{no}",
                name=f"景点{no}",
                category="sight",
                city="杭州",
                day=no,
                start_time=dtime(9, 0),
                end_time=dtime(11, 0),
                duration_minutes=120,
            )
        )
        items.append(
            VisitItem(
                item_id=f"hotel-night-d{no}",
                name="🏨 回酒店·夜间休息",
                category="hotel",
                city="杭州",
                day=no,
                start_time=dtime(20, 0),
                end_time=dtime(21, 0),
                duration_minutes=60,
                soft_pin=True,
            )
        )
        days.append(DayPlan(day=no, base_city="杭州", items=items))
    store.save(
        PlanSession(
            session_id="s-stay",
            device_id="device-1",
            state="ready",
            plan=ItineraryPlan(
                itinerary_id="it-s",
                cities=["杭州"],
                days=days,
            ),
        )
    )
    return app


def test_set_hotel_propagates_whole_stay():
    """一次 ✏️ 铺开整段住宿：同城连续夜的夜卡/晨卡都写上同一家酒店。"""
    app = _hotel_stay_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/plan/s-stay/items/hotel-night-d1/set-hotel",
            json={
                "name": "酒店甲",
                "source_poi_id": "B0X",
                "address": "甲路1号",
                "lon": 120.10,
                "lat": 30.24,
            },
            headers=DEVICE_HEADERS,
        )
    assert resp.status_code == 200
    data = resp.json()
    for no in (1, 2, 3):
        night = _hotel_item(data, f"hotel-night-d{no}")
        assert night["name"] == "酒店甲"
        assert night["poi_id"] == "B0X"
        assert night["address"] == "甲路1号"
    for no in (2, 3):
        morning = _hotel_item(data, f"hotel-morning-d{no}")
        assert morning["name"] == "🏨 从酒店出发（酒店甲）"
        assert morning["poi_id"] == "B0X"
    assert "已同步" in data["reply"]


def test_delete_night_card_removes_next_morning_card():
    """删夜卡=这一晚不住店：次日「从酒店出发」晨卡一并移除。"""
    app = _hotel_stay_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/plan/s-stay/items/hotel-night-d1/delete",
            headers=DEVICE_HEADERS,
        )
    assert resp.status_code == 200
    data = resp.json()
    ids = [i.get("item_id") for d in data["plan"]["days"] for i in d["items"]]
    assert "hotel-night-d1" not in ids
    assert "hotel-morning-d2" not in ids
    assert "hotel-morning-d3" in ids
    assert "晨卡" in data["reply"]


def test_start_applies_intake_arrival_departure_times():
    """行前信息（2026-11-14 用户拍板）：/plan/start 带去程当地到达时刻与返程
    当地离开时刻 → v0 生成后按时刻落位对应城际腿（落地定去程腿 end，起飞/
    发车定返程腿 start），并在 assumptions 披露；会话字段落档供重建。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    store = None
    app = make_app(agent)
    store = app.dependency_overrides[get_plan_sessions]()
    client = TestClient(app)
    resp = client.post(
        "/api/v1/plan/start",
        json={
            "cities": ["上海", "杭州"],
            "days": 3,
            "preferences": "喜欢走路",
            "arrival_time": "15:30",
            "departure_time": "16:00",
            "start_date": "2026-11-25",
        },
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    plan = body["plan"]
    transfers = [
        it
        for d in plan["days"]
        for it in d["items"]
        if it.get("from_city") and it.get("to_city")
    ]
    assert transfers, "intercity legs expected in v0"
    outbound = min(transfers, key=lambda it: it["day"])
    inbound = max(transfers, key=lambda it: it["day"])
    assert outbound["end_time"].startswith("15:30")  # 当地落地
    assert inbound["start_time"].startswith("16:00")  # 无返程腿时补合成腿
    assert any("15:30" in a for a in body["assumptions"])
    sid = body["session_id"]
    session = store.get(sid, device_id="device-1")
    assert session.arrival_time == "15:30"
    assert session.departure_time == "16:00"


def test_route_conflict_between_text_and_form_asks_user():
    """文字说 2 天、表单 3 天：不静默裁决，返回 confirm_route 两边差异
    （2026-11-14 用户拍板「figure out diff for user confirmation」）。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": ["上海", "西安"],
            "days": 3,
            "preferences": "",
            "brief": "西安 2 天",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-22",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "confirm_route"
    assert body["text_route"]["cities"] == ["上海", "西安"]
    assert body["text_route"]["days"] == 2
    assert body["form_route"]["cities"] == ["上海", "西安"]
    assert body["form_route"]["days"] == 3


def test_route_conflict_user_picks_form():
    """确认卡选「按表单」：文字不再当简报改写路线，按表单参数生成。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": ["上海", "西安"],
            "days": 3,
            "preferences": "喜欢走路",
            "brief": "西安 2 天",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-22",
            "route_source": "form",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    assert body["plan"]["cities"] == ["上海", "西安"]
    assert len(body["plan"]["days"]) == 3


def test_route_conflict_user_picks_text():
    """确认卡选「按文字」：表单参数作废，路线全从文字解析。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": ["上海", "西安"],
            "days": 3,
            "preferences": "西安 2 天",
            "brief": "西安 2 天",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-21",
            "route_source": "brief",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    assert body["plan"]["cities"] == ["上海", "西安"]
    assert len(body["plan"]["days"]) == 2


def test_no_route_conflict_when_text_matches_form():
    """文字与表单一致（城市同、天数同）：不进确认，直接生成。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": ["上海", "杭州"],
            "days": 3,
            "preferences": "喜欢走路",
            "brief": "上海到杭州玩3天",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-22",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"


def test_route_days_diff_between_text_and_card_dates():
    """文字 2 天、行前卡日期跨度 4 天（表单天数与文字一致）：
    不静默裁决，confirm_route 摆出 days 差异（用户拍板③）。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": ["上海", "西安"],
            "days": 2,
            "preferences": "喜欢历史",
            "brief": "西安 2 天",
            "start_date": "2026-11-16",
            "arrival_date": "2026-11-16",
            "departure_date": "2026-11-19",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "confirm_route"
    whats = [d["what"] for d in body["diffs"]]
    assert "days" in whats
    days_diff = next(d for d in body["diffs"] if d["what"] == "days")
    assert days_diff["text"] == 2
    assert days_diff["intake"] == 4


def test_numbers_diff_between_text_and_card():
    """文字里有航班号、行前卡班次为空：confirm_route 摆出 numbers 差异。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": ["上海", "杭州"],
            "days": 3,
            "preferences": "喜欢走路",
            "brief": "乘CA1234去杭州玩3天",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-22",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "confirm_route"
    numbers = next(d for d in body["diffs"] if d["what"] == "numbers")
    assert numbers["text"] == ["CA1234"]
    assert numbers["intake"] == []


def test_days_override_applies_after_route_choice():
    """确认卡选边覆写：按表单路线但天数用文字的 2 天（days_override）。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": ["上海", "西安"],
            "days": 3,
            "preferences": "喜欢历史",
            "brief": "西安 2 天",
            "route_source": "form",
            "days_override": 2,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    assert len(body["plan"]["days"]) == 2


def test_number_override_lands_on_session():
    """班次覆写落到会话（行前落位用它查班次/钉时刻）。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    store = app.dependency_overrides[get_plan_sessions]()
    client = TestClient(app)
    resp = client.post(
        "/api/v1/plan/start",
        json={
            "cities": ["上海", "杭州"],
            "days": 3,
            "preferences": "喜欢走路",
            "arrival_no_override": "G1234",
            "departure_no_override": "CA888",
            "start_date": "2026-11-25",
        },
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 200
    sid = resp.json()["session_id"]
    session = store.get(sid, device_id="device-1")
    assert session.arrival_no == "G1234"
    assert session.departure_no == "CA888"


def test_text_with_date_skips_intake_card():
    """文字里读得出出发日期=信息足够：不弹行前卡，直接按文字日期生成
    （2026-11-15 用户拍板「行前卡只在文字输入且信息不足时弹出」）。
    日期取**未来**某天（+40 天）——硬编码历日会在日历翻页后翻成过去日，
    解析器按语义正确滚下一年（2026-11-21 后 11月20日→2027），测试
    就红了（2026-11-21 CI 实锤）。"""
    from datetime import date as _date
    from datetime import timedelta as _td

    _d = _date.today() + _td(days=40)
    _text = f"{_d.month}月{_d.day}日去北京 2 天"
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": [],
            "days": 0,
            "preferences": _text,
            "brief": _text,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    plan = body["plan"]
    assert plan["cities"] == ["北京"]
    assert len(plan["days"]) == 2
    assert plan["start_date"] == _d.isoformat()


def test_text_date_span_days_unit():
    """起止日期区间 ⇒ 天数（2026-11-23 用户拍板「IF I INPUT ENOUGH
    INFORMATION, THERE SHOULD BE NO POP UP WINDOW」）：首末日期跨度正则
    直推，不依赖 LLM——11-23 早实锤 LLM 周配额 429 全灭，区间句被弹行前
    卡。动态日期取未来（+40 天），两日期都未来→同滚同不滚，跨度恒稳。"""
    from datetime import date as _date
    from datetime import timedelta as _td

    from app.api.plan import _text_date_span_days

    assert _text_date_span_days("2026-11-30到2026-12-07去西安") == 8
    assert _text_date_span_days("2026-11-30 and 2026-11-30") is None  # 同日非区间
    assert _text_date_span_days("11月30号去西安") is None  # 单日期=一日游拍板
    assert _text_date_span_days("西安玩 8 天") is None  # 无日期走旧天数解析
    assert _text_date_span_days("") is None

    d1 = _date.today() + _td(days=40)
    d2 = d1 + _td(days=7)
    _mon = [
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    ]
    assert (
        _text_date_span_days(
            "%d月%d号到%d月%d号去西安" % (d1.month, d1.day, d2.month, d2.day)
        )
        == 8
    )
    assert (
        _text_date_span_days(
            "%s %d to %s %d Beijing"
            % (_mon[d1.month - 1], d1.day, _mon[d2.month - 1], d2.day)
        )
        == 8
    )
    assert (
        _text_date_span_days(
            "%04d-%02d-%02d到%04d-%02d-%02d"
            % (d1.year, d1.month, d1.day, d2.year, d2.month, d2.day)
        )
        == 8
    )


def test_text_date_range_skips_intake_card():
    """文字给了起止日期=信息足够：不弹行前卡，天数=首末跨度直接生成
    （2026-11-23 用户实报：LLM 周配额 429，「11月30号到12月7号」被弹卡）。"""
    from datetime import date as _date
    from datetime import timedelta as _td

    d1 = _date.today() + _td(days=40)
    d2 = d1 + _td(days=1)
    text = "%d月%d号到%d月%d号去北京" % (d1.month, d1.day, d2.month, d2.day)
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {"cities": [], "days": 0, "preferences": text, "brief": text},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    assert body["plan"]["start_date"] == d1.isoformat()
    assert len(body["plan"]["days"]) == 2


def test_text_date_range_days_diff_on_card_resubmit():
    """区间天数进「days」差异：文字区间 2 天 vs 行前卡跨度 1 天 →
    confirm_route 摆差异，不静默按卡生成（拍板③对区间句同成立）。"""
    from datetime import date as _date
    from datetime import timedelta as _td

    d1 = _date.today() + _td(days=40)
    d2 = d1 + _td(days=1)
    text = "%d月%d号到%d月%d号去重庆" % (d1.month, d1.day, d2.month, d2.day)
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    first = start(
        client,
        {
            "cities": [],
            "days": 0,
            "preferences": text,
            "brief": text,
            "start_date": d1.isoformat(),
        },
    )
    assert first.status_code == 200
    assert first.json()["state"] == "ready"  # 区间句首轮直接生成，不弹卡
    second = start(
        client,
        {
            "cities": [],
            "days": 0,
            "preferences": text,
            "brief": text,
            "start_date": d1.isoformat(),
            "arrival_date": d1.isoformat(),
            "departure_date": d1.isoformat(),
        },
    )
    assert second.status_code == 200
    body = second.json()
    assert body["state"] == "confirm_route"
    days = next(d for d in body["diffs"] if d["what"] == "days")
    assert days["text"] == 2
    assert days["intake"] == 1


def test_text_without_date_asks_intake_card():
    """文字读不出出发日期：返回 state=intake（行前卡收集），不开会话。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": [],
            "days": 0,
            "preferences": "北京 2 天",
            "brief": "北京 2 天",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["state"] == "intake"


def test_text_without_date_but_card_info_provided_proceeds():
    """行前卡提交后重发（带到达/离开日期）：不再要求弹卡，直接生成。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": [],
            "days": 0,
            "preferences": "北京 2 天",
            "brief": "北京 2 天",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-21",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    assert len(body["plan"]["days"]) == 2


def test_intake_resubmit_text_vs_one_day_card_asks_confirm():
    """行前卡重发带简报（2026-11-17 用户实报「文字 2 天、弹窗 1 天、没让
    确认」案）：文字说 2 天、卡跨度 1 天 → confirm_route 摆出 days 差异，
    不静默按卡生成。两步形态=真实 H5 流（先 intake 弹卡、卡值重发）。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    first = start(
        client,
        {
            "cities": [],
            "days": 0,
            "preferences": "重庆 2 天",
            "brief": "重庆 2 天",
            # 2026-11-23 拍板「信息给足不弹卡」：首轮不带日期 → 才弹行前卡；
            # 带 start_date 时日期已给足，不再弹，差异确认改由第二轮卡值触发。
        },
    )
    assert first.status_code == 200
    assert first.json()["state"] == "intake"
    second = start(
        client,
        {
            "cities": [],
            "days": 0,
            "preferences": "重庆 2 天",
            "brief": "重庆 2 天",
            "start_date": "2026-11-20",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-20",
        },
    )
    assert second.status_code == 200
    body = second.json()
    assert body["state"] == "confirm_route"
    days = next(d for d in body["diffs"] if d["what"] == "days")
    assert days["text"] == 2
    assert days["intake"] == 1
    assert body["text_route"]["days"] == 2


def test_intake_resubmit_days_diff_survives_lost_brief():
    """行前卡重发丢简报的客户端（H5 修复前形态）：文字折进 preferences、
    days 差异照样摆（拍板③兜底），不静默按卡生成。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": [],
            "days": 0,
            "preferences": "重庆 2 天",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-20",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "confirm_route"
    days = next(d for d in body["diffs"] if d["what"] == "days")
    assert days["text"] == 2
    assert days["intake"] == 1


def test_days_pick_override_suppresses_resubmit_reask():
    """确认卡 days 选边重发（route_source 空 + days_override）：选过边不再
    二次弹卡（H5 重发带简报后必须防回环，2026-11-17）。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": [],
            "days": 0,
            "preferences": "重庆 2 天",
            "brief": "重庆 2 天",
            "start_date": "2026-11-20",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-20",
            "days_override": 2,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    assert len(body["plan"]["days"]) == 2


def test_numbers_pick_override_suppresses_resubmit_reask():
    """确认卡班次选边重发（班次覆写）：选过边不再二次弹卡。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": ["杭州"],
            "days": 3,
            "preferences": "喜欢走路",
            "brief": "乘CA1234去杭州玩3天",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-22",
            "arrival_no_override": "CA1234",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"


def test_card_days_pick_form_side_resolved_diffs_suppress_reask():
    """行前卡跨度 vs 表单天数（card_days 差异）：用户选「📋 用表单」后重发
    不带 days_override（保留侧落点=请求原值、无覆写），靠 resolved_diffs
    标记已答——不再二次弹卡，直接生成（2026-11-22 用户实报）。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    payload = {
        "cities": ["杭州"],
        "days": 3,
        "preferences": "喜欢走路",
        "brief": "去杭州玩",
        "start_date": "2026-11-20",
        "arrival_date": "2026-11-20",
        "departure_date": "2026-11-21",  # 卡跨度 2 天 ≠ 表单 3 天 → card_days
    }
    first = start(client, payload)
    assert first.status_code == 200
    body = first.json()
    assert body["state"] == "confirm_route"
    card = next(d for d in body["diffs"] if d["what"] == "card_days")
    assert card["intake"] == 2
    assert card["form"] == 3
    # 选了「用表单」：无覆写，只声明这条差异已答
    second = start(client, {**payload, "resolved_diffs": ["card_days"]})
    assert second.status_code == 200
    assert second.json()["state"] == "ready"
    assert len(second.json()["plan"]["days"]) == 3


def test_confirm_route_echoes_intake_values():
    """confirm_route 必须回显本轮的行前卡日期（2026-11-23 用户实报「卡→
    差异确认→选完又弹卡」）：客户端选边后要重发一枪，卡的日期只在本地快照
    里，快照一丢重发就缺必填出发日期 → 又弹空卡。回显给客户端补齐用。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": [],
            "days": 0,
            "brief": "杭州 3 天：西湖、灵隐寺、雷峰塔",
            "preferences": "杭州 3 天：西湖、灵隐寺、雷峰塔",
            "start_date": "2026-11-20",
            "arrival_date": "2026-11-20",
            "arrival_no": "MU5101",
            "departure_date": "2026-11-21",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "confirm_route"
    echo = body["intake"]
    assert echo["start_date"] == "2026-11-20"
    assert echo["arrival_date"] == "2026-11-20"
    assert echo["departure_date"] == "2026-11-21"
    assert echo["arrival_no"] == "MU5101"


def test_intake_popup_then_confirm_pick_carries_dates_no_reask():
    """用户实报全链路（2026-11-23）：文字缺日期 → state=intake 弹卡 → 卡上
    填开始/结束 → 文字天数与卡跨度不同 → confirm_route → 选边后重发（带卡
    值 + 覆写 + resolved_diffs）→ 必须直接生成，不得再弹行前卡。
    重发时把 confirm 回显的 intake 带回去，就是 H5 修复后的发法。"""
    agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON, V0_JSON]))
    client = client_for(agent)
    text = "杭州 3 天：西湖、灵隐寺、雷峰塔"
    base = {"cities": [], "days": 0, "brief": text, "preferences": text}
    # ① 首轮：文字没日期 → 行前卡
    first = start(client, dict(base))
    assert first.status_code == 200
    assert first.json()["state"] == "intake"
    # ② 卡上填 11-20 → 11-21（2 天），文字说 3 天 → 差异确认
    second = start(
        client,
        {
            **base,
            "start_date": "2026-11-20",
            "arrival_date": "2026-11-20",
            "departure_date": "2026-11-21",
        },
    )
    assert second.status_code == 200
    body2 = second.json()
    assert body2["state"] == "confirm_route"
    assert {d["what"] for d in body2["diffs"]} == {"days"}
    echo = body2["intake"]
    # ③ 选「✍️ 用文字天数」：days_override + 已答标记 + 回显的卡值一并重发
    third = start(
        client,
        {
            **base,
            **echo,
            "days_override": 3,
            "resolved_diffs": ["days"],
        },
    )
    assert third.status_code == 200
    body3 = third.json()
    assert body3["state"] == "ready", body3
    assert len(body3["plan"]["days"]) == 3


def _departure_session_app():
    """造一个带「晨卡→慕田峪班次点」的 ready 会话 + 假班次库（点选班次端点用）。"""
    from datetime import time as dtime

    from app.services import access_services

    agent = PlanningAgent(StubAdapter([]))
    app = make_app(agent)
    app.dependency_overrides[get_settings] = lambda: Settings(
        llm_backend="mock", amap_api_key="k", map_provider="amap"
    )
    store = app.dependency_overrides[get_plan_sessions]()
    morning = VisitItem(
        item_id="hotel-morning-d1",
        name="🏨 从酒店出发",
        category="hotel",
        city="北京",
        day=1,
        start_time=dtime(8, 30),
        end_time=dtime(9, 0),
        duration_minutes=30,
        soft_pin=True,
        anchor_location=GeoPoint(lon=116.4074, lat=39.9042),
    )
    mt = VisitItem(
        item_id="mt",
        name="慕田峪长城",
        category="sight",
        city="北京",
        day=1,
        start_time=dtime(11, 8),
        end_time=dtime(14, 8),
        duration_minutes=180,
        location=GeoPoint(lon=116.5598, lat=40.4267),
        access_mode="shuttle",
        access_boarding=GeoPoint(lon=116.3982, lat=39.8988),
        access_service_minutes=90,
        access_last_mile_minutes=8,
        access_depart_times=["07:30", "08:30", "09:30", "10:30"],
        access_return_times=["14:30", "15:30", "16:30"],
    )
    lunch = VisitItem(
        item_id="food-lunch-ph-d1",
        name="午饭（自由安排）",
        category="food",
        city="北京",
        day=1,
        start_time=dtime(14, 8),
        end_time=dtime(15, 8),
        duration_minutes=60,
        soft_pin=True,
        anchor_location=GeoPoint(lon=116.42, lat=39.92),
    )
    night = VisitItem(
        item_id="hotel-night-d1",
        name="🏨 回酒店·夜间休息",
        category="hotel",
        city="北京",
        day=1,
        start_time=dtime(21, 0),
        end_time=dtime(22, 0),
        duration_minutes=60,
        soft_pin=True,
    )
    store.save(
        PlanSession(
            session_id="s-dep",
            device_id="device-1",
            state="ready",
            plan=ItineraryPlan(
                itinerary_id="it-dep",
                cities=["北京"],
                days=[
                    DayPlan(
                        day=1,
                        base_city="北京",
                        items=[morning, mt, lunch, night],
                    )
                ],
            ),
        )
    )
    return app, access_services


def test_departure_endpoint_out_reanchors_card_and_reflows():
    """点去程班次 09:30：晨卡 = 09:30 − 打车 31 = 08:59；首站 = 09:30+90+8 = 11:08。"""
    from app.services import access_services

    app, _ = _departure_session_app()
    fake = access_services.configure_store

    class _Store:
        def access_services(self, cities):
            return [
                dict(
                    city="北京",
                    poi_name="慕田峪长城",
                    mode="shuttle",
                    service_name="前门旅游专线",
                    operator="北京旅游集散中心",
                    boarding_stop="前门大街北口",
                    boarding_lon=116.3982,
                    boarding_lat=39.8988,
                    alight_stop="慕田峪长城 P1/P4 停车场",
                    outbound_first="07:30",
                    outbound_last="10:30",
                    outbound_times=["07:30", "08:30", "09:30", "10:30"],
                    ride_minutes=90,
                    last_mile_minutes=8,
                    return_first="14:30",
                    return_last="16:30",
                    return_times=["14:30", "15:30", "16:30"],
                    official_status="verified",
                    window_source="official",
                )
            ]

    fake(_Store())
    try:
        with TestClient(app, headers={"X-Device-ID": "device-1"}) as client:
            r = client.post(
                "/api/v1/plan/s-dep/departure",
                json={
                    "item_id": "hotel-morning-d1",
                    "direction": "out",
                    "depart": "09:30",
                },
            )
            assert r.status_code == 200, r.text
            data = r.json()
            items = {i["item_id"]: i for i in data["plan"]["days"][0]["items"]}
            card = items["hotel-morning-d1"]
            assert card["start_time"].startswith("08:59")
            # 晨卡=出发时刻点（无 DURATION 出站）
            assert card["end_time"].startswith("08:59")
            assert card["duration_minutes"] == 0
            # 2026-11-17 用户拍板「到景区先吃午饭（约 12:00）再游玩」：
            # 09:30 班 11:08 到慕田峪 → 午饭 11:08-12:08 同址先吃，
            # 游览顺延 12:08-15:08（晨卡 08:59 出发不变）。
            assert items["mt"]["start_time"].startswith("12:08"), items["mt"][
                "start_time"
            ]
            assert items["mt"]["end_time"].startswith("15:08")
            lunch_card = items["food-lunch-ph-d1"]
            assert lunch_card["start_time"].startswith("11:08")
    finally:
        access_services.configure_store(None)


def test_departure_endpoint_return_shifts_visit_and_leg_departs_on_time():
    """点返程班次 15:30：离场 = 15:30 − 走回乘车点 8 = 15:22 结束。"""
    from app.services import access_services

    app, _ = _departure_session_app()

    class _Store:
        def access_services(self, cities):
            return [
                dict(
                    city="北京",
                    poi_name="慕田峪长城",
                    mode="shuttle",
                    service_name="前门旅游专线",
                    operator="北京旅游集散中心",
                    boarding_stop="前门大街北口",
                    boarding_lon=116.3982,
                    boarding_lat=39.8988,
                    alight_stop="慕田峪长城 P1/P4 停车场",
                    outbound_first="07:30",
                    outbound_last="10:30",
                    outbound_times=["07:30", "08:30", "09:30", "10:30"],
                    ride_minutes=90,
                    last_mile_minutes=8,
                    return_first="14:30",
                    return_last="16:30",
                    return_times=["14:30", "15:30", "16:30"],
                    official_status="verified",
                    window_source="official",
                )
            ]

    access_services.configure_store(_Store())
    try:
        with TestClient(app, headers={"X-Device-ID": "device-1"}) as client:
            r = client.post(
                "/api/v1/plan/s-dep/departure",
                json={"item_id": "mt", "direction": "return", "depart": "15:30"},
            )
            assert r.status_code == 200, r.text
            items = {i["item_id"]: i for i in r.json()["plan"]["days"][0]["items"]}
            mt = items["mt"]
            assert mt["end_time"].startswith("15:22")
            assert mt["access_chosen_return"] == "15:30"
    finally:
        access_services.configure_store(None)


def test_replace_hotel_candidate_type_mismatch_422():
    """备选基本类型一致（2026-11-17 拍板「HOTEL 不能成为景点的
    ALTERNATIVE」）：住宿候选不作景点原位替换，422 type_mismatch。"""
    cand = dict(
        REPLACE_CAND,
        name="杭州湖畔酒店",
        category="hotel",
        source_poi_id="ct_杭州_hotel",
    )
    agent = PlanningAgent(
        StubAdapter([V0_JSON]), poi_details=StubReplaceStore({"杭州湖畔酒店": cand})
    )
    client = client_for(agent)
    body = start(
        client, {"cities": ["上海", "杭州"], "days": 2, "preferences": "博物馆"}
    ).json()
    sid = body["session_id"]
    vid = _visit(body, "西湖")["item_id"]
    resp = client.post(
        f"/api/v1/plan/{sid}/items/{vid}/replace",
        json={"name": "杭州湖畔酒店"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 422
    assert resp.json() == {"detail": "type_mismatch"}


# --- 二期：消息轮换引擎 + start 缝形状闸（2026-11-18） ----------------------


def _seam_fake_store():
    from app.services.trip_solver.shadow.replay import SnapshotStore
    from app.services.trip_solver.types import CandidateItem

    def cand(cid, name, city, cat, tier, lon, lat, hours, pid):
        return CandidateItem(
            cid=cid,
            name=name,
            poi_id=pid,
            city=city,
            category=cat,
            tier=tier,
            lon=lon,
            lat=lat,
            opening_hours=hours,
            suggested_duration_min=90,
        )

    return SnapshotStore(
        [
            cand(
                "c1",
                "外滩",
                "上海",
                "sight",
                1,
                121.4903,
                31.2335,
                "09:00-21:00",
                "ct_上海_20",
            ),
            cand(
                "c2",
                "豫园",
                "上海",
                "sight",
                2,
                121.4921,
                31.2273,
                "09:00-18:00",
                "ct_上海_21",
            ),
            cand(
                "c3", "西湖", "杭州", "sight", 1, 120.1494, 30.2459, "全天", "ct_杭州_1"
            ),
            cand(
                "c4",
                "灵隐寺",
                "杭州",
                "sight",
                2,
                120.1000,
                30.2400,
                "07:00-18:00",
                "ct_杭州_2",
            ),
        ]
    )


def test_start_seam_serves_plain_shape_when_cpsat(monkeypatch):
    """纯表单开局（cpsat 旗 + 服务就绪）→ ts- 会话真出计划。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _seam_fake_store)
    resp = start(
        client,
        {"cities": ["上海"], "days": 1, "start_date": "2026-11-25"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"].startswith("ts-")
    assert body["plan"]["days"]


class _PreconfirmStore:
    """生成前候选卡用的最小候选池（top_pois_in_city 同源）。"""

    _rows = [
        {
            "name": name,
            "city": "上海",
            "category": "attraction",
            "source": "tripadvisor",
            "tags": ["lp"],
            "_tier": 0,
            "rating": 4.7,
        }
        for name in (
            "上海博物馆",
            "豫园",
            "南京路步行街",
            "外滩",
            "田子坊",
            "城隍庙",
        )
    ]

    def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
        return [dict(r) for r in self._rows][:limit]

    def display_names_en(self, names):
        return {}

    def nonactive_names(self, city):
        return set()

    def candidate_by_name(self, city, name):
        return None

    def match_text_names(self, city, name, limit=1):
        return []


def _preconfirm_agent() -> PlanningAgent:
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    agent._poi_details = _PreconfirmStore()
    agent._trip_items = None
    agent._wish_bindings = {}
    agent._wish_bind_misses = {}
    return agent


def test_start_preconfirm_fast_path_skips_generation(monkeypatch):
    """2026-12-05「initial planning take too long」：纯表单 + confirm_sites
    开局必须秒级出候选卡——首枪不许跑 CP-SAT 缝 / legacy 完整生成。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = _preconfirm_agent()

    def _boom(*a, **k):
        raise AssertionError("generation must not run before site confirmation")

    monkeypatch.setattr(
        "app.services.trip_solver.live.generate_session_via_trip_solver", _boom
    )
    monkeypatch.setattr(agent, "start", _boom)
    client = TestClient(make_app(agent))
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _PreconfirmStore)
    resp = start(
        client,
        {"cities": ["上海"], "days": 1, "confirm_sites": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "site_confirm"
    assert body["sites_source"] == "plan"
    assert body["sites"] == ["上海博物馆", "豫园", "南京路步行街", "外滩"]
    assert "plan" not in body  # 生成前卡不伪装成行程首屏
    assert body["site_groups"][0]["city"] == "上海"
    assert body["site_capacity"] == {"上海": 4}
    assert "各城市可安排的景点候选" in body["reply"]
    session = _session(client, agent, body["session_id"])
    assert session.plan is None
    assert session.site_list_preconfirm is True
    assert session.confirm_sites is True
    assert session.cities == ["上海"]
    assert session.days == 1
    assert session.start_date == "2026-11-25"


def test_start_preconfirm_confirm_generates_once(monkeypatch):
    """确认后只跑一次完整生成。R90b（2026-12-10「预选不是必去心愿单」）：
    必去/心愿单只收手工点选（备选勾选=added 档）+心愿+点名——默认预选
    （上海博物馆）只是确认的候选、不进必去；显式未勾的预选仍进排除项。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = _preconfirm_agent()
    client = TestClient(make_app(agent))
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _PreconfirmStore)
    resp = start(
        client,
        {"cities": ["上海"], "days": 1, "confirm_sites": True},
    )
    assert resp.status_code == 200
    sid = resp.json()["session_id"]

    calls: list[tuple[list[str], list[str]]] = []

    async def _fake_generate(session, *a, **k):
        calls.append((list(session.must_visits), list(session.avoid_sites)))
        session.plan = ItineraryPlan(
            itinerary_id="it-pre",
            cities=["上海"],
            days=[DayPlan(day=1, base_city="上海", items=[])],
        )
        session.state = "ready"
        return session

    monkeypatch.setattr(agent, "_generate_v0", _fake_generate)
    confirm = client.post(
        f"/api/v1/plan/{sid}/sites/confirm",
        json={"mandatory": ["上海博物馆", "城隍庙"]},
        headers=DEVICE_HEADERS,
    )
    assert confirm.status_code == 200
    assert len(calls) == 1
    # R90b：城隍庙=备选手工勾选（心愿单档）；上海博物馆=默认预选只作候选
    assert calls[0][0] == ["城隍庙"]
    assert calls[0][1] == ["豫园", "南京路步行街", "外滩"]
    session = _session(client, agent, sid)
    assert session.site_list_preconfirm is False
    assert session.sites_confirmed is True
    assert session.plan is not None


def test_start_preconfirm_excluded_for_brief_or_link(monkeypatch):
    """brief/链接读点轮有自己的确认卡，开局 fast path 不能抢卡。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = _preconfirm_agent()
    client = TestClient(make_app(agent))
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _PreconfirmStore)
    resp = start(
        client,
        {
            "cities": ["上海"],
            "days": 1,
            "confirm_sites": True,
            "brief": "朱家角",
        },
    )
    assert resp.status_code == 200
    # 不让 brief 读点轮抢卡：本轮不属于生成前候选卡轮。
    session = _session(client, agent, resp.json()["session_id"])
    assert session.site_list_preconfirm is False
    assert session.pending_sites_source != "plan" or session.plan is not None


def test_start_seam_absorbs_wishlist_into_musts(monkeypatch):
    """2026-11-21 成都环球中心案：全量切引擎后纯开局走引擎缝，此前 musts=[]
    硬编码把心愿单吞掉——成都行程规划结果里没有「成都环球中心」也无披露。
    修复后：本行程城市的心愿进引擎 musts（可被求解钉住），跨城心愿跳过并披露。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.trip_items import TripItemService
    from app.services.trip_solver import live as _live

    calls = []

    def _spy(**kw):
        calls.append(kw)
        # 返回一个合法的 ready 会话，让引擎缝成功路径把心愿吸收披露带出。
        plan = ItineraryPlan(
            itinerary_id="it-wish",
            cities=["成都"],
            days=[
                DayPlan(
                    day=1,
                    base_city="成都",
                    items=[
                        VisitItem(
                            item_id="v1",
                            name="成都环球中心",
                            city="成都",
                            day=1,
                            duration_minutes=90,
                            category="attraction",
                        )
                    ],
                )
            ],
        )
        s = PlanSession(
            session_id="ts-spy-wish",
            device_id="device-1",
            cities=["成都"],
            days=2,
        )
        s.plan = plan
        s.state = "ready"
        s.assumptions = list(plan.assumptions)
        return s, None

    monkeypatch.setattr(_live, "generate_session_via_trip_solver", _spy)
    svc = TripItemService()
    svc.create("成都环球中心", source="chat", city="成都", owner_device_id="device-1")
    svc.create("陕西历史博物馆", source="chat", city="西安", owner_device_id="device-1")
    agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON]), trip_items=svc)
    client = client_for(agent)

    r = start(client, {"cities": ["成都"], "days": 2, "start_date": "2026-11-25"})
    assert r.status_code == 200
    assert len(calls) == 1
    # 同城心愿进引擎必去；跨城心愿不进
    assert "成都环球中心" in calls[0]["musts"]
    assert "陕西历史博物馆" not in calls[0]["musts"]
    # 同城心愿有带入披露；跨城跳过也有披露（日志铁律：不许静默蒸发）
    assert any("已从行程中心心愿单带入必去" in a for a in r.json()["assumptions"])
    assert any(
        "陕西历史博物馆" in a and "不在本次行程城市" in a
        for a in r.json()["assumptions"]
    )


def test_start_seam_absorbs_account_owned_wishlist_e2e(monkeypatch, tmp_path):
    """2026-11-22 换设备登录心愿漏排案（F2）端到端闭环：
    账号在旧设备建的心愿（owner_account_id=alice、owner_device_id=old-device），
    换到新设备带 Bearer token 开局——token → _account_from_auth → account_id →
    引擎缝 wish_probe → _absorb_wishlist(owner_account_id) → 引擎 musts → 会话，
    整条链路必须打通。此前 _absorb_wishlist 只读 device，跨设备账号心愿看板
    看得到、规划不排且无披露。用隔离 SQLite 账号库，不污染生产。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.api.auth import router as auth_router
    from app.api.itineraries import get_account_service
    from app.services.accounts import AccountService
    from app.services.state_persist import SqliteStateBackend
    from app.services.trip_items import TripItemService
    from app.services.trip_solver import live as _live

    made: list[PlanSession] = []

    def _spy(**kw):
        calls.append(kw)
        plan = ItineraryPlan(
            itinerary_id="it-acct-wish",
            cities=["成都"],
            days=[
                DayPlan(
                    day=1,
                    base_city="成都",
                    items=[
                        VisitItem(
                            item_id="v1",
                            name="成都环球中心",
                            city="成都",
                            day=1,
                            duration_minutes=90,
                            category="attraction",
                        )
                    ],
                )
            ],
        )
        s = PlanSession(
            session_id="ts-acct-wish",
            device_id="new-device",
            cities=["成都"],
            days=2,
        )
        s.plan = plan
        s.state = "ready"
        s.assumptions = list(plan.assumptions)
        made.append(s)
        return s, None

    calls: list[dict] = []
    monkeypatch.setattr(_live, "generate_session_via_trip_solver", _spy)

    # 账号 alice 在旧设备建的心愿（本次换到 new-device 开局）
    svc = TripItemService()
    svc.create(
        "成都环球中心",
        source="chat",
        city="成都",
        owner_device_id="old-device",
        owner_account_id="alice",
    )
    # 隔离锚：别的账号 + 别的设备的心愿不得被 alice 的会话捞走（USER ID 隔离）
    svc.create(
        "都江堰",
        source="chat",
        city="成都",
        owner_device_id="another-device",
        owner_account_id="someone-else",
    )
    agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON]), trip_items=svc)
    app = make_app(agent)

    # 真账号服务（隔离 SQLite）——注册拿真 token，verify_token 能解析
    account = AccountService(
        SqliteStateBackend(str(tmp_path / "accounts.db")), InMemoryItineraryStore()
    )
    app.dependency_overrides[get_account_service] = lambda: account
    app.include_router(auth_router)
    client = TestClient(app)

    reg = client.post(
        "/api/v1/auth/register",
        json={"username": "alice", "password": "secret6"},
        headers={"X-Device-ID": "old-device"},
    )
    assert reg.status_code == 201, reg.text
    token = reg.json()["token"]

    # 换设备 + 真 Bearer token 开局
    r = client.post(
        "/api/v1/plan/start",
        json={"cities": ["成都"], "days": 2, "start_date": "2026-11-25"},
        headers={
            "X-Device-ID": "new-device",
            "Authorization": f"Bearer {token}",
        },
    )
    assert r.status_code == 200, r.text
    assert len(calls) == 1
    # 正向：跨设备账号心愿进引擎必去
    assert "成都环球中心" in calls[0]["musts"], calls[0]["musts"]
    # 反向隔离锚：别的账号心愿不进
    assert "都江堰" not in calls[0]["musts"]
    # 会话记住登录账号，供后续 message/replan 继续按账号读心愿
    assert made and made[0].account_id == "alice"
    # 带入披露上卡（不许静默）
    assert any("已从行程中心心愿单带入必去" in a for a in r.json()["assumptions"])


def test_start_seam_forwards_intake_constraints_to_engine(monkeypatch):
    """R13p：API 缝必须把行前班次/分城/原始日期透传给引擎——此前只传
    已折好的 arrival_day/departure_day，原始日期缺失，同会话重排
    _session_snapshot 重算中途转移日时读空（约束静默丢失）。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.trip_solver import live as _live

    calls: list[dict] = []

    def _spy(**kw):
        calls.append(kw)
        plan = ItineraryPlan(
            itinerary_id="it-r13p-api",
            cities=["上海"],
            days=[
                DayPlan(
                    day=1,
                    base_city="上海",
                    items=[
                        VisitItem(
                            item_id="v1",
                            name="外滩",
                            city="上海",
                            day=1,
                            duration_minutes=90,
                            category="attraction",
                        )
                    ],
                )
            ],
        )
        s = PlanSession(
            session_id="ts-r13p-api", device_id="device-1", cities=["上海"], days=1
        )
        s.plan = plan
        s.state = "ready"
        s.assumptions = list(plan.assumptions)
        return s, None

    monkeypatch.setattr(_live, "generate_session_via_trip_solver", _spy)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _seam_fake_store)
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": ["上海"],
            "days": 1,
            "start_date": "2026-11-25",
            "arrival_no": "G123",
            "departure_no": "G456",
            "arrival_date": "2026-11-25",
            "departure_date": "2026-11-25",
            "city_days": {"上海": 1},
            "intercity_mode": "train",
        },
    )
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1
    kw = calls[0]
    assert kw["arrival_no"] == "G123"
    assert kw["departure_no"] == "G456"
    assert kw["arrival_date"] == "2026-11-25"
    assert kw["departure_date"] == "2026-11-25"
    assert kw["city_days"] == {"上海": 1}
    assert kw["intercity_mode"] == "train"


def test_start_seam_wishlist_e2e_real_solver(monkeypatch):
    """真实引擎 E2E（不 spy）：cpsat 纯开局 + 心愿单同城心愿 →
    ts- 会话真出计划，心愿被绑定成必去、卡在场、披露上卡。这是
    「成都环球中心漏排」案的结论性闭环——心愿从 API 缝进引擎并落到卡。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.trip_items import TripItemService

    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _seam_fake_store)
    svc = TripItemService()
    # 外滩在 _seam_fake_store 里有候选（city=上海），能被 must 真绑定钉入
    svc.create("外滩", source="chat", city="上海", owner_device_id="device-1")
    agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON]), trip_items=svc)
    client = client_for(agent)

    r = start(client, {"cities": ["上海"], "days": 1, "start_date": "2026-11-25"})
    assert r.status_code == 200
    body = r.json()
    # 引擎缝真跑：ts- 会话
    assert body["session_id"].startswith("ts-")
    # 心愿带入披露上卡（日志铁律）
    assert any("已从行程中心心愿单带入必去" in a for a in body["assumptions"])
    assert any("外滩" in a for a in body["assumptions"])
    # 心愿 POI 真落进行程卡（不是只在披露里出现）
    names = [
        it.get("name")
        for day in (body["plan"].get("days") or [])
        for it in (day.get("items") or [])
    ]
    assert any(n and "外滩" in n for n in names), names
    # 会话 must_visits 反映吸收结果，供后续 replan 复用
    sess = _session(client, agent, body["session_id"])
    assert any("外滩" in (m or "") for m in (sess.must_visits or []))


def test_start_legacy_still_absorbs_wishlist(monkeypatch):
    """反向锚：legacy 路径（TRIP_SOLVER=legacy）仍由 _generate_v0 自己吸收，
    API 缝不得重复报披露或重复写 musts。"""
    monkeypatch.setenv("TRIP_SOLVER", "legacy")
    from app.services.trip_items import TripItemService

    svc = TripItemService()
    svc.create("成都环球中心", source="chat", city="成都", owner_device_id="device-1")
    agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON]), trip_items=svc)
    client = client_for(agent)
    r = start(client, {"cities": ["成都"], "days": 2, "start_date": "2026-11-25"})
    assert r.status_code == 200
    # legacy 会话自己吸收一次；API 缝（seam_wish_* 为空）不叠加第二次披露
    # （clarify/site_confirm 轮无 assumptions 字段时用空列表兜底）
    assert (
        sum("已从行程中心心愿单带入必去" in a for a in r.json().get("assumptions", []))
        <= 1
    )


def test_start_seam_direct_connects_city_days_and_modes(monkeypatch):
    """R8 形状闸收窄：分城天数（C-17 拆窗镜像）/指定城际/确认卡 override
    折算透传引擎；brief/带图开局仍留 legacy 读点确认轮。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.trip_solver import live as _live

    calls = []

    def _spy(**kw):
        calls.append(kw)
        return None, None

    monkeypatch.setattr(_live, "generate_session_via_trip_solver", _spy)
    agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON, V0_JSON]))
    client = client_for(agent)
    r1 = start(
        client,
        {"cities": ["上海", "杭州"], "days": 3, "city_days": {"杭州": 1}},
    )
    assert r1.status_code == 200
    assert len(calls) == 1
    assert calls[0]["city_days"] == {"杭州": 1}
    r2 = start(
        client,
        {
            "cities": ["上海", "杭州"],
            "days": 3,
            "intercity_mode": "train",
            "arrival_no": "G7541",
            "days_override": 2,
            "intake": True,
        },
    )
    assert r2.status_code == 200
    assert len(calls) == 2
    assert calls[1]["intercity_mode"] == "train"
    assert calls[1]["days"] == 2
    assert calls[1]["arrival_no"] == "G7541"
    r3 = start(client, {"cities": ["上海"], "days": 2, "brief": "想去杭州玩两天"})
    assert r3.status_code == 200
    assert len(calls) == 2  # brief 开局仍留 legacy 读点确认轮


def test_message_new_trip_restart_via_engine(monkeypatch):
    """消息轮换引擎：换局纯路线声明 → 新行程走模型引擎（新 ts- 会话）。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _seam_fake_store)
    r0 = start(client, {"cities": ["上海"], "days": 1, "start_date": "2026-11-25"})
    sid = r0.json()["session_id"]
    assert sid.startswith("ts-")
    r1 = client.post(
        "/api/v1/plan/%s/message" % sid,
        json={"text": "重新规划，去杭州玩1天"},
        headers=DEVICE_HEADERS,
    )
    assert r1.status_code == 200
    body = r1.json()
    assert body["new_trip"] is True
    assert body["session_id"].startswith("ts-")
    assert body["session_id"] != sid
    assert body["lane"]["intent"] == "new_trip"


def test_message_new_trip_with_sites_via_engine(monkeypatch):
    """点名长句换局 → 引擎承接（2026-11-18 拍板「点名长句也换 CP-SAT」）：
    必去短语进 musts、精确名绑定落卡；整句不再落 legacy。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _seam_fake_store)
    r0 = start(client, {"cities": ["上海"], "days": 2, "start_date": "2026-11-25"})
    sid = r0.json()["session_id"]
    r1 = client.post(
        "/api/v1/plan/%s/message" % sid,
        json={"text": "重新规划，去杭州玩1天，必去灵隐寺"},
        headers=DEVICE_HEADERS,
    )
    assert r1.status_code == 200
    body = r1.json()
    assert body["new_trip"] is True
    assert body["session_id"].startswith("ts-")
    assert body["session_id"] != sid
    names = [item["name"] for day in body["plan"]["days"] for item in day["items"]]
    assert "灵隐寺" in names


def test_message_new_trip_named_phrase_binds_best_known(monkeypatch):
    """库外点名（楼外楼不在底库）→ 短语仍进 musts；绑定链文本匹配合并
    到短语内最近已知点（西湖）——卡上落真实可游点，不再整句蒸发。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _seam_fake_store)
    r0 = start(client, {"cities": ["上海"], "days": 2, "start_date": "2026-11-25"})
    sid = r0.json()["session_id"]
    r1 = client.post(
        "/api/v1/plan/%s/message" % sid,
        json={"text": "重新规划，去杭州玩1天，必去西湖边上的楼外楼"},
        headers=DEVICE_HEADERS,
    )
    assert r1.status_code == 200
    body = r1.json()
    assert body["new_trip"] is True
    assert body["session_id"].startswith("ts-")
    names = [item["name"] for day in body["plan"]["days"] for item in day["items"]]
    assert "西湖" in names


def test_message_restart_seam_absorbs_wishlist(monkeypatch):
    """2026-11-22 换局缝吞心愿案：换局重开走 cpsat 引擎缝时，此前 musts
    只带点名短语、完全不读心愿单（引擎成功静默、失败回落 legacy 反而吸收）。
    修复后：本行程城市心愿进 musts 落卡 + 带入披露，跨城心愿跳过并披露。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.trip_items import TripItemService

    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _seam_fake_store)
    svc = TripItemService()
    svc.create("西湖", source="chat", city="杭州", owner_device_id="device-1")
    svc.create("外滩", source="chat", city="上海", owner_device_id="device-1")
    agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON]), trip_items=svc)
    client = client_for(agent)

    r0 = start(client, {"cities": ["上海"], "days": 1, "start_date": "2026-11-25"})
    assert r0.status_code == 200
    sid = r0.json()["session_id"]
    r1 = client.post(
        "/api/v1/plan/%s/message" % sid,
        json={"text": "重新规划，去杭州玩1天"},
        headers=DEVICE_HEADERS,
    )
    assert r1.status_code == 200
    body = r1.json()
    assert body["new_trip"] is True
    assert body["session_id"].startswith("ts-")
    # message 的 HTTP body 不带 assumptions（_plan_turn_body 字段集），
    # 披露与 must_visits 落在会话本体——读 store 断言
    sess = _session(client, agent, body["session_id"])
    a = sess.assumptions or []
    # 同城心愿（西湖/杭州）带入；跨城心愿（外滩/上海）跳过披露
    assert any("已从行程中心心愿单带入必去" in x and "西湖" in x for x in a), a
    assert any("外滩" in x and "不在本次行程城市" in x for x in a), a
    assert any("西湖" in (m or "") for m in (sess.must_visits or []))
    names = [
        it.get("name")
        for day in (body["plan"].get("days") or [])
        for it in (day.get("items") or [])
    ]
    assert any(n and "西湖" in n for n in names), names


def test_message_new_trip_preferences_stay_legacy(monkeypatch):
    """无点名标记的偏好残渣（行程别太赶）→ 仍落 legacy 管线：引擎
    musts=硬覆盖，偏好语义不对等（R8 偏好重排走 _generate_v0 钩子）。
    换局缝 spy 在 r0（start 缝自己会调引擎）之后安装，只看换局请求。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.trip_solver import live as _live

    calls = []

    def _spy(**kw):
        calls.append(kw)
        return None, None

    agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    r0 = start(client, {"cities": ["上海"], "days": 2, "start_date": "2026-11-25"})
    sid = r0.json()["session_id"]
    monkeypatch.setattr(_live, "generate_session_via_trip_solver", _spy)
    r1 = client.post(
        "/api/v1/plan/%s/message" % sid,
        json={"text": "重新规划，去杭州玩1天，行程别太赶"},
        headers=DEVICE_HEADERS,
    )
    assert r1.status_code == 200
    body = r1.json()
    assert body["new_trip"] is True
    # 换局缝未被调用（残渣=偏好文本，无点名短语）→ legacy restart 管线
    assert calls == []
    assert not body["session_id"].startswith("ts-")


def test_restart_named_musts_extraction():
    """点名短语提取（离线纯函数）：强意图标记/连接词拆分/负向语境/
    琐碎短语黑名单/想去不读。"""
    from app.api.plan import _restart_named_musts as f

    assert f("重新规划，去杭州玩1天") == []
    assert f("重新规划，去杭州玩1天，必去灵隐寺") == ["灵隐寺"]
    assert f("重新规划，必去灵隐寺和宋城") == ["灵隐寺", "宋城"]
    assert f("重新规划，必去：西湖、灵隐寺") == ["西湖", "灵隐寺"]
    assert f("重新规划，去杭州玩1天，必去灵隐寺，必去宋城") == [
        "灵隐寺",
        "宋城",
    ]
    assert f("不必去西湖") == []
    assert f("别必去西湖") == []
    assert f("必去西湖边上的楼外楼") == ["西湖边上的楼外楼"]
    assert f("想去灵隐寺") == []
    assert f("必去然后回酒店休息") == []
    assert f("行程别太赶") == []
    # R13l：动词尾巴剥除 + 纯吃意图不出硬必去（e2e 实锤「必去吃烤鸭」
    # 产出骨架幽灵卡「吃烤鸭」定时观光卡——吃意图留偏好软通道，
    # R8 荐餐链继续承担「想吃烤鸭」→烤鸭店推荐）。
    assert f("必去吃烤鸭") == []
    assert f("一定要去故宫看看") == ["故宫"]
    assert f("必去喝咖啡") == []


def test_restart_seam_no_stale_intake_carry(monkeypatch):
    """R13k：引擎换局缝镜像 legacy restart_with_brief 的 fresh-start
    语义——旧行程的行前信息（班次/时刻）不带入新局（此前引擎缝多传
    session.arrival_*/departure_*：换城市重启带着旧航班号=与 legacy
    分歧）。"""

    from fastapi.testclient import TestClient

    from app.main import app

    calls: list = []

    def _fake_generate(**kwargs):
        calls.append(dict(kwargs))
        return None, None  # 未就绪形态：缝回落，参数已捕获

    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.trip_solver import live as _live

    monkeypatch.setattr(_live, "generate_session_via_trip_solver", _fake_generate)

    client = TestClient(app)
    r0 = client.post(
        "/api/v1/plan/start",
        json={"cities": ["北京"], "days": 2, "start_date": "2026-11-26"},
        headers={"X-Device-ID": "d-r13k"},
    )
    sid = r0.json()["session_id"]
    calls.clear()  # 只看 message 流（start 请求本身会打一次缝）
    # 换城市才触发换局（new_trip_brief 要求城市变化——同城市=改良不换局）
    client.post(
        "/api/v1/plan/%s/message" % sid,
        json={"text": "重新规划，去西安玩4天，必去兵马俑"},
        headers={"X-Device-ID": "d-r13k"},
    )
    # 缝必须真的跑过（防空洞断言——首版探针教训：dict.update 合并
    # 污染+同城市不换局=空洞双杀）
    assert calls, "engine restart seam must run for a city-changing restart"
    kw = calls[-1]
    assert kw.get("cities") == ["西安"], kw
    assert "兵马俑" in (kw.get("musts") or []), kw
    for stale in ("arrival_no", "departure_no", "arrival_time", "departure_time"):
        assert stale not in kw, (stale, kw)


# --- R8：_generate_v0 偏好重排换引擎（钩子） -------------------------------


def test_generate_v0_routes_replan_through_engine(monkeypatch):
    """拍板「偏好重排也要换 CP-SAT」：形状 OK + 缝未先试 → 引擎重解
    （_collect_candidates 哨兵证明 legacy 管线没跑）。"""
    import asyncio

    from app.services.agent.plan import PlanSession
    from app.services.itinerary.models import DayPlan, ItineraryPlan
    from app.services.trip_solver import live as _live

    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([]))
    session = PlanSession(
        session_id="sess-r8",
        device_id="d8",
        cities=["上海"],
        days=1,
        start_date="2026-11-25",
        must_visits=["外滩"],
        preferences="喜欢博物馆人文",
    )
    calls = {}

    async def _boom(*a, **k):
        raise AssertionError("legacy pipeline must not run when engine serves")

    monkeypatch.setattr(agent, "_collect_candidates", _boom)
    monkeypatch.setattr(
        "app.services.poi_details.get_poi_detail_store", _seam_fake_store
    )

    def _fake_replan(
        sess,
        *,
        store,
        extra_assumptions=None,
        budget_s=3.0,
        weather_lookup=None,
        food_rows=None,
    ):
        calls["sid"] = sess.session_id
        plan = ItineraryPlan(
            itinerary_id="it-r8",
            cities=list(sess.cities),
            days=[DayPlan(day=1, base_city=sess.cities[0], items=[])],
        )
        plan.assumptions = ["引擎重排"]
        sess.plan = plan
        sess.assumptions = ["引擎重排"] + list(extra_assumptions or [])
        sess.state = "ready"

        class _O:
            engine = "cpsat"
            fallback = False
            disclosures = []

        return _O()

    monkeypatch.setattr(_live, "replan_session_via_trip_solver", _fake_replan)
    out = asyncio.run(agent._generate_v0(session, extra_assumptions=["偏好已兑现"]))
    assert calls["sid"] == "sess-r8"
    assert out.session_id == "sess-r8"
    assert session.state == "ready"
    assert session.history[-1].role == "assistant"
    assert "偏好已兑现" in session.assumptions


def test_generate_v0_routes_confirmed_brief_sites_through_engine(monkeypatch):
    """2026-11-22「fix all」#3 验证锚：简报/图片首屏的读点确认轮留 legacy
    （交互 NLU，引擎不会提问）——但用户确认落 must_visits 之后的
    _generate_v0 收尾必须走引擎缝（自造点/确认点折 musts，B-01 缝不吞
    点），绝不静默整段走 legacy。"""
    import asyncio

    from app.services.agent.plan import PlanSession
    from app.services.itinerary.models import DayPlan, ItineraryPlan
    from app.services.trip_solver import live as _live

    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([]))
    # confirm_sites 之后的会话形状：确认点已落 must_visits，plan 还没生成
    session = PlanSession(
        session_id="sess-confirm",
        device_id="d9",
        cities=["北京", "西安", "北京"],
        days=7,
        start_date="2026-11-25",
        must_visits=["兵马俑"],
        city_days={"西安": 3, "北京": 1},
        origin_days=3,
    )
    calls = {}

    async def _boom(*a, **k):
        raise AssertionError("legacy pipeline must not run when engine serves")

    monkeypatch.setattr(agent, "_collect_candidates", _boom)
    monkeypatch.setattr(
        "app.services.poi_details.get_poi_detail_store", _seam_fake_store
    )

    def _fake_replan(
        sess,
        *,
        store,
        extra_assumptions=None,
        budget_s=3.0,
        weather_lookup=None,
        food_rows=None,
    ):
        calls["musts"] = list(sess.must_visits)
        calls["origin_days"] = int(getattr(sess, "origin_days", 0) or 0)
        plan = ItineraryPlan(
            itinerary_id="it-confirm",
            cities=list(sess.cities),
            days=[DayPlan(day=i, base_city="西安", items=[]) for i in range(1, 8)],
        )
        plan.assumptions = ["引擎重排"]
        sess.plan = plan
        sess.assumptions = ["引擎重排"] + list(extra_assumptions or [])
        sess.state = "ready"

        class _O:
            engine = "cpsat"
            fallback = False
            disclosures = []

        return _O()

    monkeypatch.setattr(_live, "replan_session_via_trip_solver", _fake_replan)
    out = asyncio.run(agent._generate_v0(session))
    assert calls["musts"] == ["兵马俑"]
    assert calls["origin_days"] == 3
    assert out.state == "ready"
    assert out.plan is not None


def test_generate_v0_falls_back_when_seam_attempted(monkeypatch):
    """api 缝已尝试过（ContextVar）→ 钩子不重试，legacy 管线接管。"""
    import asyncio

    from app.services.agent.plan import PlanSession
    from app.services.trip_solver.entry import (
        reset_seam_attempted,
        set_seam_attempted,
    )

    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([]))
    session = PlanSession(
        session_id="sess-r8b",
        device_id="d8",
        cities=["上海"],
        days=1,
        start_date="2026-11-25",
        must_visits=[],
    )

    async def _sentinel(*a, **k):
        raise RuntimeError("legacy-path")

    monkeypatch.setattr(agent, "_collect_candidates", _sentinel)
    token = set_seam_attempted()
    try:
        with pytest.raises(RuntimeError, match="legacy-path"):
            asyncio.run(agent._generate_v0(session))
    finally:
        reset_seam_attempted(token)


# --- R8b：裸偏好语句 → 全量引擎重排 ----------------------------------------


def test_bare_preference_statement_detector():
    from app.services.agent.plan import _bare_preference_statement

    # 纯品类偏好 → 触发
    assert _bare_preference_statement("我喜欢博物馆") is True
    assert _bare_preference_statement("多排几家博物馆") is True
    assert _bare_preference_statement("喜欢博物馆和美食") is True
    assert _bare_preference_statement("想看演出") is True
    # 点名/心愿/结构变更 → 各走原道
    assert _bare_preference_statement("必去灵隐寺") is False
    assert _bare_preference_statement("想去故宫") is False
    assert _bare_preference_statement("加个景山") is False
    assert _bare_preference_statement("把行程改成3天") is False
    assert _bare_preference_statement("重新规划去杭州") is False
    # 风格词（非品类）不触发；空句不触发
    assert _bare_preference_statement("慢慢逛就行") is False
    assert _bare_preference_statement("") is False


def test_bare_preference_message_routes_to_full_replan(monkeypatch):
    """「我喜欢博物馆」在 ready 会话上 → preferences 留存 + 全量重排
    （_generate_v0 的 R8 钩子自动换引擎）。"""
    import asyncio

    from app.services.agent.plan import PlanSession
    from app.services.itinerary.models import DayPlan, ItineraryPlan

    agent = PlanningAgent(StubAdapter([]))
    plan = ItineraryPlan(
        itinerary_id="it-r8b",
        cities=["上海"],
        days=[DayPlan(day=1, base_city="上海", items=[])],
    )
    plan.assumptions = []
    session = PlanSession(
        session_id="sess-r8b",
        device_id="d9",
        cities=["上海"],
        days=1,
        start_date="2026-11-25",
        must_visits=["外滩"],
        plan=plan,
    )
    seen = {}

    async def _fake_v0(sess, *, extra_assumptions=None):
        seen["prefs"] = sess.preferences
        seen["extra"] = list(extra_assumptions or [])
        return sess

    monkeypatch.setattr(agent, "_generate_v0", _fake_v0)
    out_sess, reply, _change = asyncio.run(
        agent._apply_conversation(session, "我喜欢博物馆")
    )
    assert "我喜欢博物馆" in (seen.get("prefs") or "")
    assert any("已按你的偏好重排" in a for a in seen.get("extra", []))
    assert out_sess.session_id == "sess-r8b"


# ---------- R8-S4: restart named-musts whole-name priority ----------


def test_restart_named_musts_whole_name_and_junk():
    from app.api.plan import _restart_named_musts

    class _S:
        def candidate_by_name(self, city, name):
            return {"name": name} if name == "福和慧" and city == "上海" else None

    # 整名精确命中：不裂词
    assert _restart_named_musts("必去福和慧", store=_S(), cities=["上海"]) == ["福和慧"]
    # 无店（离线路径）：裂词后单字碎片全弃 → 空返（落 legacy 读点确认轮）
    assert _restart_named_musts("必去福和慧") == []
    # 库外多名仍按连接词裂开（现状保留）
    assert _restart_named_musts("必去外滩和豫园") == ["外滩", "豫园"]


def test_message_restart_food_must_whole_name(monkeypatch):
    """R8-S4 live 形状：换局点名餐厅（名含「和」）整名进 musts → 落 any-槽
    餐卡（S2b）；不再裂成『福』『慧』两张骨架卡。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.trip_solver.shadow.replay import SnapshotStore
    from app.services.trip_solver.types import CandidateItem

    rows = [
        CandidateItem(
            cid="c1",
            name="西湖",
            poi_id="ct_杭州_1",
            city="杭州",
            category="sight",
            tier=1,
            lon=120.1494,
            lat=30.2459,
            opening_hours="全天",
            suggested_duration_min=90,
        ),
        CandidateItem(
            cid="c2",
            name="福和慧",
            poi_id="ct_杭州_food_1",
            city="杭州",
            category="food",
            tier=2,
            lon=120.12,
            lat=30.25,
            opening_hours="11:00-20:30",
            suggested_duration_min=90,
        ),
    ]
    monkeypatch.setattr(
        "app.api.plan.get_poi_detail_store", lambda: SnapshotStore(rows)
    )
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    # R11 垄断适配（2026-11-19 拍板「cpsat 失败=诚实披露」）：r0 的上海
    # 开局在两行杭州 fake store 上引擎必退化（fallback）——旧契约落
    # legacy 生成，垄断下缝失败=503。r0 只为建会话：缝引擎暂替「未尝试」
    # （(None, None) 无 fallback outcome，agent.start 照旧、同样以偏好轮
    # clarify 收场，与旧 r0 终态一致）；r1 前还原真引擎验整名不裂词。
    from app.services.trip_solver import live as _live

    _real_generate = _live.generate_session_via_trip_solver
    monkeypatch.setattr(
        _live, "generate_session_via_trip_solver", lambda **kw: (None, None)
    )
    r0 = start(client, {"cities": ["上海"], "days": 1, "start_date": "2026-11-25"})
    monkeypatch.setattr(_live, "generate_session_via_trip_solver", _real_generate)
    sid = r0.json()["session_id"]
    # R8b 收口修正（原文本同城「去上海玩」不触发 new_trip_brief 换局闸
    # ——目的地未换，走会话内插位而非换局引擎路径，stub 耗尽红）：改
    # 跨城形态忠于测试意图（换局 + 餐厅整名不裂词）；fake store 仅上
    # 海行，跨城后快照绑定链骨架兜底落「福和慧」整名卡（B-01 缝不吞点）。
    r1 = client.post(
        "/api/v1/plan/%s/message" % sid,
        json={"text": "重新规划，去杭州玩1天，必去福和慧"},
        headers=DEVICE_HEADERS,
    )
    assert r1.status_code == 200
    body = r1.json()
    assert body["session_id"].startswith("ts-")
    names = [i["name"] for d in body["plan"]["days"] for i in d["items"]]
    assert "福和慧" in names
    assert "福" not in names and "慧" not in names


def test_midtrip_intake_start_serves_via_engine(monkeypatch):
    """R9-2：中途转移日开局（D2 到达/D2 离开）→ 引擎直服（端点闸拆除）。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _seam_fake_store)
    resp = start(
        client,
        {
            "cities": ["上海"],
            "days": 2,
            "start_date": "2026-11-25",
            "arrival_date": "2026-11-26",
            "arrival_time": "12:00",
            "departure_date": "2026-11-27",
            "departure_time": "20:00",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"].startswith("ts-")
    assert body["plan"]["days"]


def test_apply_with_repair_routes_through_engine(monkeypatch):
    """R10（拍板「anywhere legacy exists, switch to cp-sat」）：纯 move
    结构 diff → F-50 引擎编辑重解（_apply_structural 哨兵证明 legacy
    修复管线没跑）；库外卡/复杂 diff → legacy 管线原样。"""
    import asyncio

    from test_trip_solver_live import _edit_store

    from app.services.agent.plan import DiffOp, PlanSession
    from app.services.trip_solver.live import replan_session_via_trip_solver

    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    session = PlanSession(
        session_id="sess-r10",
        device_id="dr",
        cities=["上海"],
        days=2,
        start_date="2026-11-25",
        must_visits=["外滩", "豫园"],
        preferences="",
    )
    out = replan_session_via_trip_solver(session, store=_edit_store())
    assert out is not None and session.plan is not None

    async def _legacy_sentinel(*a, **k):
        raise AssertionError("legacy repair pipeline must not run")

    monkeypatch.setattr(agent, "_apply_structural", _legacy_sentinel)
    monkeypatch.setattr("app.services.poi_details.get_poi_detail_store", _edit_store)
    card = next(
        it
        for d in session.plan.days
        for it in d.items
        if it.day == 1 and (it.category or "") not in ("food", "hotel")
    )
    plan, summary, notes = asyncio.run(
        agent._apply_with_repair(
            session,
            [DiffOp(op="move", item_id=card.item_id, new_day=2)],
            "把" + card.name + "挪到第二天",
        )
    )
    assert plan is not None
    moved = [it for d in plan.days for it in d.items if it.name == card.name]
    assert moved and moved[0].day == 2


# --- R11：cpsat 垄断（引擎失败=诚实披露，绝不静默换 legacy） ----------------


def test_generate_v0_engine_failure_falls_to_legacy(monkeypatch):
    """R12 质量营救：cpsat 旗 + 引擎已试且失败（fallback outcome）→ 不抛
    异常，披露随附、legacy 生成管线接管（哨兵验证被调）。"""
    import asyncio

    from app.services.agent.plan import PlanSession
    from app.services.trip_solver import live as _live

    class _Out:
        engine = "legacy"
        fallback = True
        disclosures = [{"zh": "x", "en": "y"}]

    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([]))
    session = PlanSession(
        session_id="sess-r12a",
        device_id="da",
        cities=["上海"],
        days=1,
        start_date="2026-11-25",
    )
    monkeypatch.setattr(
        "app.services.poi_details.get_poi_detail_store", _seam_fake_store
    )
    monkeypatch.setattr(_live, "replan_session_via_trip_solver", lambda *a, **k: _Out())

    async def _legacy_sentinel(*a, **k):
        raise RuntimeError("legacy-path")

    monkeypatch.setattr(agent, "_collect_candidates", _legacy_sentinel)
    # cpsat 旗 + 引擎失败 → 落 legacy 管线（哨兵响）——不再上抛垄断异常
    with pytest.raises(RuntimeError, match="legacy-path"):
        asyncio.run(agent._generate_v0(session))
    assert session.plan is None  # legacy 未完成（哨兵截断）——计划不动


def test_apply_intake_times_skipped_when_engine_served(monkeypatch):
    """cpsat 旗 + 引擎服务本会话 → start 尾部不再跑 legacy 的
    _apply_intake_times（哨兵不响、流程完整跑通、标记 finally 清掉）；
    legacy 旗对照：legacy 道生成 v0 后哨兵必响（守卫不拦 legacy）。"""
    import asyncio

    from app.services.itinerary.models import DayPlan, ItineraryPlan
    from app.services.trip_solver import live as _live

    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    monkeypatch.setattr(
        "app.services.poi_details.get_poi_detail_store", _seam_fake_store
    )

    async def _intake_sentinel(*a, **k):
        raise RuntimeError("intake-ran")

    monkeypatch.setattr(agent, "_apply_intake_times", _intake_sentinel)

    def _fake_replan(
        sess,
        *,
        store,
        extra_assumptions=None,
        budget_s=3.0,
        weather_lookup=None,
        food_rows=None,
    ):
        plan = ItineraryPlan(
            itinerary_id="it-r11b",
            cities=list(sess.cities),
            days=[DayPlan(day=1, base_city=sess.cities[0], items=[])],
        )
        plan.assumptions = ["引擎生成"]
        sess.plan = plan
        sess.assumptions = ["引擎生成"] + list(extra_assumptions or [])
        sess.state = "ready"

        class _O:
            engine = "cpsat"
            fallback = False
            disclosures = []

        return _O()

    monkeypatch.setattr(_live, "replan_session_via_trip_solver", _fake_replan)
    out = asyncio.run(
        agent.start(
            device_id="db",
            cities=["杭州"],
            days=2,
            start_date="2026-11-25",
            preferences="随便逛逛",
            brief="11月25日出发去杭州玩两天",
        )
    )
    assert out.plan is not None
    assert out.state == "ready"
    assert agent._ts_engine_served_sid == ""  # finally 清掉
    # legacy 旗对照：真 replan 在 legacy 旗直接返回 None（不重试），legacy
    # 道生成 v0 后必跑 _apply_intake_times（哨兵响=守卫没拦 legacy）
    monkeypatch.setattr(_live, "replan_session_via_trip_solver", lambda *a, **k: None)
    monkeypatch.delenv("TRIP_SOLVER", raising=False)
    with pytest.raises(RuntimeError, match="intake-ran"):
        asyncio.run(
            agent.start(
                device_id="db",
                cities=["杭州"],
                days=2,
                start_date="2026-11-25",
                preferences="随便逛逛",
                brief="11月25日出发去杭州玩两天",
            )
        )


def test_start_seam_engine_failure_legacy_rescue(monkeypatch):
    """R12 质量营救：start 缝引擎失败（fallback outcome）→ agent.start
    （legacy）接管服务 + 缝披露随附（assumptions），不是 503。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.agent.plan import PlanSession
    from app.services.trip_solver import live as _live

    class _Out:
        engine = "legacy"
        fallback = True
        disclosures = [{"zh": "旧引擎披露行", "en": "legacy disclosure"}]

    monkeypatch.setattr(
        _live, "generate_session_via_trip_solver", lambda **kw: (None, _Out())
    )
    agent = PlanningAgent(StubAdapter([]))
    app = make_app(agent)
    client = TestClient(app)
    served = {}

    async def _fake_start(**kw):
        s = PlanSession(
            session_id="sess-legacy-rescue",
            device_id=kw.get("device_id") or "d",
            cities=kw.get("cities") or ["上海"],
            days=1,
            start_date="2026-11-25",
        )
        s.state = "ready"
        served["sid"] = s.session_id
        return s

    monkeypatch.setattr(agent, "start", _fake_start)
    resp = start(client, {"cities": ["上海"], "days": 1, "start_date": "2026-11-25"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == served["sid"]  # legacy 接管服务


def test_edit_hook_failure_falls_to_legacy_repair(monkeypatch):
    """R12 质量营救：ops 全可映射 + 引擎编辑交不出计划 → 落 legacy 修复
    管线（哨兵验证被调）——不再「原计划不动+披露」硬停。"""
    import asyncio

    from test_trip_solver_live import _edit_store

    from app.services.agent.plan import DiffOp, PlanSession
    from app.services.trip_solver import live as _live
    from app.services.trip_solver.live import replan_session_via_trip_solver

    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    session = PlanSession(
        session_id="sess-r12d",
        device_id="dd",
        cities=["上海"],
        days=2,
        start_date="2026-11-25",
        must_visits=["外滩", "豫园"],
        preferences="",
    )
    out = replan_session_via_trip_solver(session, store=_edit_store())
    assert out is not None and session.plan is not None

    def _legacy_sentinel(*a, **k):
        raise RuntimeError("legacy-repair-path")

    monkeypatch.setattr(agent, "_apply_structural", _legacy_sentinel)
    monkeypatch.setattr("app.services.poi_details.get_poi_detail_store", _edit_store)
    monkeypatch.setattr(
        _live, "edit_session_via_trip_solver", lambda *a, **k: (None, None)
    )
    card = next(
        it
        for d in session.plan.days
        for it in d.items
        if it.day == 1 and (it.category or "") not in ("food", "hotel")
    )
    with pytest.raises(RuntimeError, match="legacy-repair-path"):
        asyncio.run(
            agent._apply_with_repair(
                session,
                [DiffOp(op="move", item_id=card.item_id, new_day=2)],
                "把" + card.name + "挪到第二天",
            )
        )


def test_message_restart_engine_failure_legacy_rescue(monkeypatch):
    """R12 质量营救：换局缝引擎失败 → restart_with_brief（legacy）接管
    + 披露随附（assumptions），原会话不动语义照旧（重开新会话）。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.agent.plan import PlanSession
    from app.services.trip_solver import live as _live

    class _Out:
        engine = "legacy"
        fallback = True
        disclosures = [{"zh": "旧引擎披露行", "en": "legacy disclosure"}]

    monkeypatch.setattr(
        _live, "generate_session_via_trip_solver", lambda **kw: (None, _Out())
    )
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _seam_fake_store)
    r0 = start(client, {"cities": ["上海"], "days": 1, "start_date": "2026-11-25"})
    sid = r0.json()["session_id"]
    served = {}

    async def _fake_restart(sess, text, brief):
        fresh = PlanSession(
            session_id="sess-restart-rescue",
            device_id=sess.device_id,
            cities=brief[0],
            days=brief[1] or 1,
            start_date=sess.start_date,
        )
        fresh.state = "ready"
        fresh.assumptions = []
        served["sid"] = fresh.session_id
        return fresh, "已按新行程重开一局"

    monkeypatch.setattr(agent, "restart_with_brief", _fake_restart)
    r1 = client.post(
        "/api/v1/plan/%s/message" % sid,
        json={"text": "重新规划，去杭州玩1天"},
        headers=DEVICE_HEADERS,
    )
    assert r1.status_code == 200
    body = r1.json()
    assert body["session_id"] == served["sid"]  # legacy 接管（新会话）
    assert body["new_trip"] is True


def test_message_restart_unserved_legacy_rescue(monkeypatch):
    """R12 质量营救：换局缝未先试的形状（非 auto 城际）→
    restart_with_brief 内 _generate_v0 钩子引擎「不接」（None）→ 不抛
    503，落 legacy 管线服务 + 披露随附。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.trip_solver import live as _live

    monkeypatch.setattr(_live, "replan_session_via_trip_solver", lambda *a, **k: None)
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    r0 = start(
        client,
        {
            "cities": ["杭州"],
            "days": 2,
            "start_date": "2026-11-25",
            "brief": "11月25日出发去杭州玩两天",
        },
    )
    assert r0.status_code == 200
    sid = r0.json()["session_id"]
    r1 = client.post(
        "/api/v1/plan/%s/message" % sid,
        json={"text": "重新规划，去上海玩1天，火车出行"},
        headers=DEVICE_HEADERS,
    )
    # 非 auto 城际 → 缝不接 → restart_with_brief（legacy）接管：
    # stub 驱动的 legacy 重开完成、不是 503
    assert r1.status_code == 200
    body = r1.json()
    assert body.get("new_trip") is True
    assert body.get("plan") is not None


# --------------------------------------- R13m 引擎形状的班次点选端到端


def _engine_departure_session_app():
    """引擎形状 ready 会话：去程卡(access-out-mt) + 访问卡(带班次窗口) +
    同址午餐 + 回城卡(access-return-mt) + 夜卡（点选班次端点用）。"""
    from datetime import time as dtime

    agent = PlanningAgent(StubAdapter([]))
    app = make_app(agent)
    app.dependency_overrides[get_settings] = lambda: Settings(
        llm_backend="mock", amap_api_key="k", map_provider="amap"
    )
    store = app.dependency_overrides[get_plan_sessions]()
    out = VisitItem(
        item_id="access-out-mt",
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
    mt = VisitItem(
        item_id="mt",
        name="慕田峪长城",
        category="sight",
        city="北京",
        day=1,
        start_time=dtime(10, 8),
        end_time=dtime(13, 28),
        duration_minutes=200,
        location=GeoPoint(lon=116.5598, lat=40.4267),
        access_mode="shuttle",
        access_boarding=GeoPoint(lon=116.3982, lat=39.8988),
        access_service_minutes=98,
        access_ride_minutes=90,
        access_last_mile_minutes=8,
        access_boarding_stop="前门大街北口",
        access_service_name="前门旅游专线",
        access_depart_times=["07:30", "08:30", "09:30", "10:30"],
        access_return_times=["14:30", "15:30", "16:30"],
    )
    lunch = VisitItem(
        item_id="meal-lunch-1",
        name="午餐",
        category="food",
        city="北京",
        day=1,
        start_time=dtime(13, 28),
        end_time=dtime(14, 28),
        duration_minutes=60,
        anchor_location=GeoPoint(lon=116.5598, lat=40.4267),
    )
    ret = VisitItem(
        item_id="access-return-mt",
        name="回城",
        category="transfer",
        city="北京",
        day=1,
        start_time=dtime(14, 30),
        end_time=dtime(16, 8),
        duration_minutes=98,
        synthetic=True,
    )
    night = VisitItem(
        item_id="hotel-night-d1",
        name="🏨 回酒店·夜间休息",
        category="hotel",
        city="北京",
        day=1,
        start_time=dtime(21, 0),
        end_time=dtime(22, 0),
        duration_minutes=60,
        soft_pin=True,
    )
    store.save(
        PlanSession(
            session_id="s-depe",
            device_id="device-1",
            state="ready",
            plan=ItineraryPlan(
                itinerary_id="it-depe",
                cities=["北京"],
                days=[
                    DayPlan(
                        day=1,
                        base_city="北京",
                        items=[out, mt, lunch, ret, night],
                    )
                ],
            ),
        )
    )
    return app


def _engine_mutianyu_store():
    from app.services import access_services

    class _Store:
        def access_services(self, cities):
            return [
                dict(
                    city="北京",
                    poi_name="慕田峪长城",
                    mode="shuttle",
                    service_name="前门旅游专线",
                    operator="北京旅游集散中心",
                    boarding_stop="前门大街北口",
                    boarding_lon=116.3982,
                    boarding_lat=39.8988,
                    alight_stop="慕田峪长城 P1/P4 停车场",
                    outbound_first="07:30",
                    outbound_last="10:30",
                    outbound_times=["07:30", "08:30", "09:30", "10:30"],
                    ride_minutes=90,
                    last_mile_minutes=8,
                    return_first="14:30",
                    return_last="16:30",
                    return_times=["14:30", "15:30", "16:30"],
                    official_status="verified",
                    window_source="official",
                )
            ]

    access_services.configure_store(_Store())
    return access_services


def test_departure_endpoint_engine_out_card_retimes_and_keeps_chips():
    """R13m：引擎去程卡点选 09:30——卡即班次段：重定发车 09:30、级联当天、
    点选值落去程卡+景区卡；响应仍带班次 chips 数据（owner=去程卡）。"""
    access_services = _engine_mutianyu_store()
    app = _engine_departure_session_app()
    try:
        with TestClient(app, headers={"X-Device-ID": "device-1"}) as client:
            r = client.post(
                "/api/v1/plan/s-depe/departure",
                json={
                    "item_id": "access-out-mt",
                    "direction": "out",
                    "depart": "09:30",
                },
            )
            assert r.status_code == 200, r.text
            items = {i["item_id"]: i for i in r.json()["plan"]["days"][0]["items"]}
            out = items["access-out-mt"]
            assert out["start_time"].startswith("09:30")
            assert out["access_chosen_depart"] == "09:30"
            mt = items["mt"]
            assert mt["access_chosen_depart"] == "09:30"  # poi 身份锚同步
            # 首站 ≥ 09:30 + 90 车 + 8 落客
            assert mt["start_time"] >= "11:08"
            # 班次 chips 数据随响应（重排后重 annotate 仍推导）
            leg = out.get("next_leg_detail") or {}
            assert leg.get("departures") == [
                "07:30",
                "08:30",
                "09:30",
                "10:30",
            ]
            assert leg.get("returns") == ["14:30", "15:30", "16:30"]
            assert leg.get("depart_time") == "09:30"
            assert leg.get("owner_item_id") == "access-out-mt"
    finally:
        access_services.configure_store(None)


def test_departure_endpoint_engine_return_shifts_site():
    """R13m：引擎形状点返程班次 15:30——离场 = 15:30 − 走回乘车点 8。"""
    access_services = _engine_mutianyu_store()
    app = _engine_departure_session_app()
    try:
        with TestClient(app, headers={"X-Device-ID": "device-1"}) as client:
            r = client.post(
                "/api/v1/plan/s-depe/departure",
                json={
                    "item_id": "mt",
                    "direction": "return",
                    "depart": "15:30",
                },
            )
            assert r.status_code == 200, r.text
            items = {i["item_id"]: i for i in r.json()["plan"]["days"][0]["items"]}
            mt = items["mt"]
            # R13m 不变量：点选值落卡 + 离场不晚于所选班次 + 班车回城链
            # 在场。（「离场=班次−走回」的精确 15:22 是 legacy 晨卡形状的
            # 口径；引擎日空白午餐锚在远郊点时 legacy 先午餐 heal 会重排
            # 当天，离场按 heal 收敛、展示班次可能顺延一班——heal 栈与
            # 引擎 Q4（11:00 闸）的既有冲突，另轮挂账。）
            assert mt["access_chosen_return"] == "15:30"
            assert mt["end_time"] <= "15:30"
            assert (mt.get("next_leg_detail") or {}).get("direction") == ("return")
            rets = [i for k, i in items.items() if k.startswith("access-return-")]
            assert rets  # 班车回城卡在场（非打车兜底）
            leg = rets[0].get("next_leg_detail") or {}
            assert leg.get("departures")
    finally:
        access_services.configure_store(None)


# --------------------------------------- R13o③ 升旗锚缝接线（猴补丁验证）


def test_departure_turn_runs_flag_schedule(monkeypatch):
    """R13o③：消息回合出站缝调用升旗锚（引擎 replan/edit 的新计划
    此前不带旗时）。猴补丁记录调用。"""
    import app.services.agent.plan as agent_plan_mod

    called = {}

    def _fake_flag(plan):
        called["plan"] = plan

    monkeypatch.setattr(
        agent_plan_mod, "_apply_flag_schedule", _fake_flag, raising=True
    )
    access_services = _engine_mutianyu_store()
    app = _engine_departure_session_app()
    try:
        with TestClient(app, headers={"X-Device-ID": "device-1"}) as client:
            r = client.post(
                "/api/v1/plan/s-depe/departure",
                json={
                    "item_id": "access-out-mt",
                    "direction": "out",
                    "depart": "09:30",
                },
            )
            assert r.status_code == 200, r.text
    finally:
        access_services.configure_store(None)
    assert "plan" in called
    assert called["plan"].days


# --------------------------------------- R13q 点选班次上下游对齐


def _engine_departure_session_app_with_morning(pinned_morning: bool = False):
    """R13q 会话形状：R13m 引擎形状 + 晨卡（C-13 打包窗 07:15-07:45）+
    嵌套同址午餐占位（F-22，soft_pin 保时刻）+ 240 满档景区 + 回城卡。"""
    from datetime import time as dtime

    agent = PlanningAgent(StubAdapter([]))
    app = make_app(agent)
    app.dependency_overrides[get_settings] = lambda: Settings(
        llm_backend="mock", amap_api_key="k", map_provider="amap"
    )
    store = app.dependency_overrides[get_plan_sessions]()
    morning = VisitItem(
        item_id="hotel-morning-d1",
        name="🏨 从酒店出发",
        category="hotel",
        city="北京",
        day=1,
        start_time=dtime(7, 15),
        end_time=dtime(7, 45),
        duration_minutes=30,
        synthetic=True,
        soft_pin=True,
        pinned=pinned_morning,
    )
    out = VisitItem(
        item_id="access-out-mt",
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
    mt = VisitItem(
        item_id="mt",
        name="慕田峪长城",
        category="sight",
        city="北京",
        day=1,
        start_time=dtime(10, 8),
        end_time=dtime(14, 8),
        duration_minutes=240,
        location=GeoPoint(lon=116.5598, lat=40.4267),
        access_mode="shuttle",
        access_boarding=GeoPoint(lon=116.3982, lat=39.8988),
        access_service_minutes=98,
        access_ride_minutes=90,
        access_last_mile_minutes=8,
        access_boarding_stop="前门大街北口",
        access_service_name="前门旅游专线",
        access_depart_times=["07:30", "08:30", "09:30", "10:30"],
        access_return_times=["14:30", "15:30", "16:30"],
    )
    lunch = VisitItem(
        item_id="food-lunch-ph-d1",
        name="午饭（自由安排）",
        category="food",
        city="北京",
        day=1,
        start_time=dtime(12, 0),
        end_time=dtime(13, 0),
        duration_minutes=60,
        anchor_location=GeoPoint(lon=116.5598, lat=40.4267),
        soft_pin=True,
    )
    ret = VisitItem(
        item_id="access-return-mt",
        name="回城",
        category="transfer",
        city="北京",
        day=1,
        start_time=dtime(14, 30),
        end_time=dtime(16, 0),
        duration_minutes=90,
        synthetic=True,
    )
    night = VisitItem(
        item_id="hotel-night-d1",
        name="🏨 回酒店·夜间休息",
        category="hotel",
        city="北京",
        day=1,
        start_time=dtime(21, 0),
        end_time=dtime(22, 0),
        duration_minutes=60,
        soft_pin=True,
    )
    store.save(
        PlanSession(
            session_id="s-depe-m",
            device_id="device-1",
            state="ready",
            plan=ItineraryPlan(
                itinerary_id="it-depe-m",
                cities=["北京"],
                days=[
                    DayPlan(
                        day=1,
                        base_city="北京",
                        items=[morning, out, mt, lunch, ret, night],
                    )
                ],
            ),
        )
    )
    return app


def test_departure_engine_out_shifts_morning_and_snaps_return():
    """R13q：点选去程班次——晨卡（上一层）随班次同移（双向），回城卡对齐
    最早真实返程班；嵌套午餐占位早散场不再把返向 board 基拉回中位。"""
    access_services = _engine_mutianyu_store()
    app = _engine_departure_session_app_with_morning()
    try:
        with TestClient(app, headers={"X-Device-ID": "device-1"}) as client:
            r = client.post(
                "/api/v1/plan/s-depe-m/departure",
                json={
                    "item_id": "access-out-mt",
                    "direction": "out",
                    "depart": "09:30",
                },
            )
            assert r.status_code == 200, r.text
            body = r.json()
            items = {i["item_id"]: i for i in body["plan"]["days"][0]["items"]}
            # 晨卡（上一层）随班次 +1h 平移：07:15 → 08:15，notes 说明
            assert items["hotel-morning-d1"]["start_time"].startswith("08:15")
            assert "08:15" in (body.get("reply") or "")
            out = items["access-out-mt"]
            assert out["start_time"].startswith("09:30")
            assert out["access_chosen_depart"] == "09:30"
            assert items["mt"]["start_time"] >= "11:08"
            # 回城卡=真实返程班 15:30，不是游标幽灵 15:08
            ret = items.get("access-return-mt")
            assert ret is not None and ret["start_time"].startswith("15:30")
            site_leg = items["mt"].get("next_leg_detail") or {}
            assert site_leg.get("depart_time") == "15:30"
            # 反向：再点 07:30——晨卡随班次 −2h 回移、回城落回首班
            r2 = client.post(
                "/api/v1/plan/s-depe-m/departure",
                json={
                    "item_id": "access-out-mt",
                    "direction": "out",
                    "depart": "07:30",
                },
            )
            assert r2.status_code == 200, r2.text
            items2 = {i["item_id"]: i for i in r2.json()["plan"]["days"][0]["items"]}
            assert items2["hotel-morning-d1"]["start_time"].startswith("06:15")
            ret2 = items2.get("access-return-mt")
            assert ret2 is not None and ret2["start_time"].startswith("14:30")
    finally:
        access_services.configure_store(None)


def test_departure_engine_out_respects_pinned_morning():
    """R13q：用户钉住（铁律 19）的晨卡不随班次平移。"""
    access_services = _engine_mutianyu_store()
    app = _engine_departure_session_app_with_morning(pinned_morning=True)
    try:
        with TestClient(app, headers={"X-Device-ID": "device-1"}) as client:
            r = client.post(
                "/api/v1/plan/s-depe-m/departure",
                json={
                    "item_id": "access-out-mt",
                    "direction": "out",
                    "depart": "09:30",
                },
            )
            assert r.status_code == 200, r.text
            items = {i["item_id"]: i for i in r.json()["plan"]["days"][0]["items"]}
            assert items["hotel-morning-d1"]["start_time"].startswith("07:15")
            assert items["access-out-mt"]["start_time"].startswith("09:30")
    finally:
        access_services.configure_store(None)


def test_departure_engine_return_click_lands_return_card_on_schedule():
    """R13q：点返程班次——回城卡落在真实返程班上且与景区卡返向 chips 一致。

    （所选班次客观不可行时——景区末端被既有餐锚/compact 机制推晚，R13o
    挂账在案——展示班次顺延到下一真实班，但绝不落游标幽灵时刻。）
    """
    access_services = _engine_mutianyu_store()
    app = _engine_departure_session_app_with_morning()
    try:
        with TestClient(app, headers={"X-Device-ID": "device-1"}) as client:
            r = client.post(
                "/api/v1/plan/s-depe-m/departure",
                json={"item_id": "mt", "direction": "return", "depart": "15:30"},
            )
            assert r.status_code == 200, r.text
            items = {i["item_id"]: i for i in r.json()["plan"]["days"][0]["items"]}
            mt = items["mt"]
            assert mt["access_chosen_return"] == "15:30"  # 点选值落卡
            ret = items.get("access-return-mt")
            assert ret is not None and ret["start_time"] is not None
            site_leg = mt.get("next_leg_detail") or {}
            # 回城卡时刻 = 返向链真实班次，且在返程时刻表内
            assert site_leg.get("depart_time") == ret["start_time"][:5]
            assert ret["start_time"][:5] in ["14:30", "15:30", "16:30"]
    finally:
        access_services.configure_store(None)


def test_start_seam_fallback_folds_named_musts(monkeypatch):
    """R19（2026-11-23 兵马俑案）：引擎缝回落 legacy 时点名必去并进会话。

    引擎缝从 preferences 收「必去」类短语（live/message 换局缝同源
    _restart_named_musts），回落路径此前不带——回落会话 must_visits 空、
    必去只剩软偏好，覆盖审计整链盲（隔离实例探针实锤：陕历博被 geo 闸
    移出后无横幅、无想去 chip、无审计披露）。"""
    from app.services.trip_solver import live as _live
    from app.services.trip_solver.entry import SolveOutcome

    monkeypatch.setenv("TRIP_SOLVER", "cpsat")

    def _fake_generate(**kwargs):
        return None, SolveOutcome(
            engine="cpsat",
            requested="cpsat",
            fallback=True,
            disclosures=[
                {
                    "zh": (
                        "行程由现行引擎生成（新求解引擎未就绪/已回滚，"
                        "TRIP_SOLVER=legacy 语义）"
                    ),
                    "en": "legacy semantics",
                }
            ],
        )

    monkeypatch.setattr(_live, "generate_session_via_trip_solver", _fake_generate)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _seam_fake_store)
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": ["上海"],
            "days": 1,
            "start_date": "2026-11-25",
            "preferences": "必去外滩",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # 缝回落 → legacy 会话（非 ts-），回落披露随附
    assert not body["session_id"].startswith("ts-")
    assert any("行程由现行引擎生成" in a for a in body["assumptions"])
    # 点名必去并进会话（键供覆盖审计使用；若 legacy 盘面没排上，横幅照报）
    sess = _session(client, agent, body["session_id"])
    assert any("外滩" in (m or "") for m in (sess.must_visits or []))


def test_start_seam_served_engine_does_not_double_fold(monkeypatch):
    """反向锚：缝成功（引擎服务）时不得把点名必去重复折叠/重复披露——
    引擎快照绑定链自己管 musts，fallback 折叠只属于回落分支。"""
    from app.services.trip_solver import live as _live
    from app.services.trip_solver.assembly import assemble
    from app.services.trip_solver.types import Solution, SolutionItem

    monkeypatch.setenv("TRIP_SOLVER", "cpsat")

    def _fake_generate(**kwargs):
        from app.services.trip_solver.snapshot import FactSnapshot
        from app.services.trip_solver.types import (
            CandidateItem,
            RequestedItem,
            TripRequest,
        )

        snap = FactSnapshot(
            schema_version=2,
            request=TripRequest(
                days=1,
                cities=("上海",),
                musts=(RequestedItem(rid="r1", name="外滩", poi_id="ct_上海_20"),),
            ),
            candidates=(
                CandidateItem(
                    cid="c1",
                    name="外滩",
                    poi_id="ct_上海_20",
                    kind="requested",
                    rid="r1",
                    category="sight",
                    lon=121.4903,
                    lat=31.2335,
                    opening_hours="09:00-21:00",
                    suggested_duration_min=90,
                ),
            ),
            source="synthetic",
        )
        plan = assemble(
            Solution(
                status="OPTIMAL",
                items=[SolutionItem(cid="c1", day=1, start_min=540, end_min=630)],
            ),
            snap,
        )
        s = PlanSession(
            session_id="ts-r19-served", device_id="device-1", cities=["上海"], days=1
        )
        s.plan = plan
        s.state = "ready"
        s.assumptions = list(plan.assumptions)
        return s, None

    monkeypatch.setattr(_live, "generate_session_via_trip_solver", _fake_generate)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _seam_fake_store)
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    resp = start(
        client,
        {
            "cities": ["上海"],
            "days": 1,
            "start_date": "2026-11-25",
            "preferences": "必去外滩",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["session_id"].startswith("ts-")
    assert not any("行程由现行引擎生成" in a for a in body["assumptions"])
    # 必去已由引擎绑定排卡：无「未排上」横幅（键匹配链路）
    assert body["plan"].get("unarranged_musts") in (None, [])


def test_restart_named_musts_priority_rank():
    """PRIORITY RANK 措辞硬收（2026-11-22 用户令「景点选择按 PRIORITY
    RANK，legacy 与 cp-sat 同一套选点逻辑」）：「X是最高优先级(的景点)」
    「最高优先级是X」「X必去/必玩」「最想去X」「首选X」此前被吞成软
    偏好——兵马俑漏排事故根因之一。否定语境/软品类偏好不收。"""
    from app.api.plan import _restart_named_musts as f

    assert f("兵马俑是最高优先级的景点") == ["兵马俑"]
    assert f("兵马俑是这次旅行的最高优先级") == ["兵马俑"]
    assert f("兵马俑必去") == ["兵马俑"]
    assert f("华清宫必玩") == ["华清宫"]
    assert f("最高优先级是兵马俑") == ["兵马俑"]
    assert f("最想去兵马俑") == ["兵马俑"]
    assert f("首选：兵马俑") == ["兵马俑"]
    # 主语前带指示词/前缀不吞整段
    assert f("这次西安游兵马俑是最高优先级", cities=["西安"]) == ["兵马俑"]
    # 否定语境与软偏好不收
    assert f("博物馆不是最高优先级") == []
    assert f("不必去西湖") == []
    assert f("喜欢博物馆和美食") == []


# ---------------------------------------------------------------------------
# 引擎缝（cpsat）路径集成回归——2026-11-23 三连返工守门。


# ---------------------------------------------------------------------------
# 引擎缝（cpsat）路径集成回归——2026-11-23 三连返工守门。
# origin_days 功能三次「线上坏、测试绿」的根因都是 legacy/stub 测试没覆盖
# 引擎态：materialize 漏传回显（恒 0）、SW 旧壳掩盖。以下用例必须跑在
# TRIP_SOLVER=cpsat 下，钉死引擎缝全链路行为。


def _engine_seam_store():
    """_seam_fake_store 加厚版：上海 4 个候选。origin_days=2 要起始城两天
    都有货——2 个候选第二天排空 → 退化闸回落 legacy，测不到引擎回显。"""
    from app.services.trip_solver.shadow.replay import SnapshotStore
    from app.services.trip_solver.types import CandidateItem

    def cand(cid, name, city, cat, tier, lon, lat, hours, pid):
        return CandidateItem(
            cid=cid,
            name=name,
            poi_id=pid,
            city=city,
            category=cat,
            tier=tier,
            lon=lon,
            lat=lat,
            opening_hours=hours,
            suggested_duration_min=90,
        )

    return SnapshotStore(
        [
            cand(
                "c1",
                "外滩",
                "上海",
                "sight",
                1,
                121.4903,
                31.2335,
                "09:00-21:00",
                "ct_上海_20",
            ),
            cand(
                "c2",
                "豫园",
                "上海",
                "sight",
                2,
                121.4921,
                31.2273,
                "09:00-18:00",
                "ct_上海_21",
            ),
            cand(
                "c5",
                "南京东路",
                "上海",
                "sight",
                1,
                121.4800,
                31.2360,
                "09:00-22:00",
                "ct_上海_22",
            ),
            cand(
                "c6",
                "田子坊",
                "上海",
                "sight",
                2,
                121.4660,
                31.2100,
                "10:00-22:00",
                "ct_上海_23",
            ),
            cand(
                "c3", "西湖", "杭州", "sight", 1, 120.1494, 30.2459, "全天", "ct_杭州_1"
            ),
            cand(
                "c4",
                "灵隐寺",
                "杭州",
                "sight",
                2,
                120.1000,
                30.2400,
                "07:00-18:00",
                "ct_杭州_2",
            ),
        ]
    )


def test_engine_seam_echoes_origin_days(monkeypatch):
    """引擎缝下 origin_days 回显不得再丢（materialize 曾漏传 → 线上恒 0）。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _engine_seam_store)
    resp = start(
        client,
        {"cities": ["上海"], "days": 3, "origin_days": 2, "start_date": "2026-11-25"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "ready"
    assert body["session_id"].startswith("ts-")
    plan = body["plan"]
    # 回显本体：起始城天数必须原样回来（这是被抹 0 的那处）
    assert plan.get("origin_days") == 2
    days = plan["days"]
    assert len(days) == 3


def test_engine_seam_resolved_diffs_suppress_reask(monkeypatch):
    """引擎缝下确认卡选保留侧不再二次弹卡：route_source=form（brief 落）+
    resolved_diffs=[card_days] → 直接进引擎缝出 ts- 行程。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _engine_seam_store)
    # 第一轮：文字路线（玩2天+班次号）vs 表单 3 天 → confirm_route（days 等差异）
    resp1 = start(
        client,
        {
            "cities": ["上海"],
            "days": 3,
            "brief": "乘MU5101去上海玩2天",
            "arrival_date": "2026-12-05",
            "departure_date": "2026-12-07",
        },
    )
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1["state"] == "confirm_route"
    diff_keys = {d.get("what") for d in body1.get("diffs") or []}
    assert {"route", "days"} <= diff_keys
    # 第二轮：按表单（brief 不再随发）+ 三条差异全部已答 → ready，
    # 不再二次弹卡，直接进引擎缝出 ts- 行程
    resp2 = start(
        client,
        {
            "cities": ["上海"],
            "days": 3,
            "arrival_date": "2026-12-05",
            "departure_date": "2026-12-07",
            "route_source": "form",
            "resolved_diffs": sorted(diff_keys),
        },
    )
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["state"] == "ready"
    assert body2["session_id"].startswith("ts-")
    assert body2["plan"]["days"]


def test_engine_seam_intake_confirm_resend_with_echo_generates(monkeypatch):
    """引擎缝全链路（2026-11-23 用户实报「行前卡 → 差异确认 → 选完又弹
    行前卡」）：confirm_route 回显本轮卡值 → 客户端选边后连同回显重发 →
    引擎缝直接出 ts- 行程，不得再返回 state=intake。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    app = make_app(agent)
    client = TestClient(app)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _engine_seam_store)
    resp1 = start(
        client,
        {
            "cities": ["上海"],
            "days": 3,
            "brief": "乘MU5101去上海玩2天",
            "arrival_date": "2026-12-05",
            "departure_date": "2026-12-07",
        },
    )
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert body1["state"] == "confirm_route"
    echo = body1["intake"]
    assert echo["arrival_date"] == "2026-12-05"
    assert echo["departure_date"] == "2026-12-07"
    diff_keys = {d.get("what") for d in body1.get("diffs") or []}
    # 选「📋 用表单」：brief 落、卡值随回显带回
    resp2 = start(
        client,
        {
            "cities": ["上海"],
            "days": 3,
            **echo,
            "route_source": "form",
            "resolved_diffs": sorted(diff_keys),
        },
    )
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["state"] == "ready", body2
    assert body2["session_id"].startswith("ts-")
    assert len(body2["plan"]["days"]) == 3


def test_long_text_sites_without_date_asks_intake_card():
    """2026-11-23 用户实报「贴文字让 LLM 读点，必填的日期没问」：长文本
    （≥ _MIN_BRIEF_TEXT，会进 LLM 读点/site_confirm 流程）+表单城市天数齐
    但请求没带日期 → 不得被「默认下周一」静默吞掉，必须弹行前卡收日期。
    直发 client.post 绕过 start() 的自动补日期。"""
    import app.services.agent.plan as _plan_mod

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(_plan_mod, "_PREF_ROUND_ENABLED", False)
    try:
        agent = PlanningAgent(StubAdapter([V0_JSON]))
        resp = client_for(agent).post(
            "/api/v1/plan/start",
            json={
                "cities": ["杭州"],
                "days": 3,
                "preferences": "喜欢走路",
                # ≥ _MIN_BRIEF_TEXT(24) 的读点文本，全文无任何日期
                "brief": "Day1 西湖断桥雷峰塔，Day2 灵隐寺飞来峰，Day3 西溪湿地",
            },
            headers=DEVICE_HEADERS,
        )
        assert resp.status_code == 200
        assert resp.json()["state"] == "intake"
    finally:
        monkeypatch.undo()


def test_long_text_sites_with_date_no_intake_card():
    """同上但请求带了出发日期：信息给足，不再弹卡（日期从请求直读）。"""
    import app.services.agent.plan as _plan_mod

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(_plan_mod, "_PREF_ROUND_ENABLED", False)
    try:
        agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON, V0_JSON]))
        resp = client_for(agent).post(
            "/api/v1/plan/start",
            json={
                "cities": ["杭州"],
                "days": 3,
                "preferences": "喜欢走路",
                "brief": "Day1 西湖断桥雷峰塔，Day2 灵隐寺飞来峰，Day3 西溪湿地",
                "start_date": "2026-12-07",
            },
            headers=DEVICE_HEADERS,
        )
        assert resp.status_code == 200
        assert resp.json()["state"] != "intake"
    finally:
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# D-12（2026-12-03）：开局 brief 点名必去进引擎缝。
# 双道守门：legacy/引擎同 brief 对照；引擎态钉死 musts 入参 + 披露 +
# 否定语义 + 心愿单去重。引擎回归必须跑 cpsat 态（三连返工铁律）。
# ---------------------------------------------------------------------------


def _brief_must_spy(calls, *, cities=("上海",), sid="ts-spy-brief"):
    """返回一个 ready 会话 spy：记录引擎缝 musts 入参，出合法 ts- 会话。"""
    from app.services.trip_solver import live as _live

    def _spy(**kw):
        calls.append(kw)
        plan = ItineraryPlan(
            itinerary_id="it-brief",
            cities=list(cities),
            days=[
                DayPlan(
                    day=1,
                    base_city=cities[0],
                    items=[
                        VisitItem(
                            item_id="v1",
                            name="外滩",
                            city="上海",
                            day=1,
                            duration_minutes=90,
                            category="attraction",
                        )
                    ],
                )
            ],
        )
        s = PlanSession(
            session_id=sid, device_id="device-1", cities=list(cities), days=2
        )
        s.plan = plan
        s.state = "ready"
        s.assumptions = list(plan.assumptions)
        return s, None

    return _live, _spy


def test_engine_seam_brief_named_musts_reach_musts_and_disclosed(monkeypatch):
    """引擎道：brief-only「必去外滩、西湖」入缝 musts + 上卡披露。

    R60 闸翻转后 brief 直达缝、preferences 不再折入——此前 live 只在
    preferences 通道收点名，brief 必去静默丢失（外滩/西湖案）。
    """
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    calls = []
    _live, _spy = _brief_must_spy(calls)
    monkeypatch.setattr(_live, "generate_session_via_trip_solver", _spy)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _engine_seam_store)
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    resp = start(
        client_for(agent),
        {
            "cities": ["上海"],
            "days": 2,
            "start_date": "2026-11-25",
            "brief": "必去外滩和西湖",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["session_id"].startswith("ts-")
    assert len(calls) == 1
    # 点名必去进引擎 musts（不再是空/只心愿单）
    assert "外滩" in calls[0]["musts"]
    assert "西湖" in calls[0]["musts"]
    # 带入披露上卡（日志铁律：不许静默）
    assert any("已从简报带入必去" in a for a in body["assumptions"])
    assert any(
        "已从简报带入必去" in a and "外滩" in a and "西湖" in a
        for a in body["assumptions"]
    )


def test_engine_seam_brief_named_musts_negation(monkeypatch):
    """引擎道否定语义：「必去外滩、不去西湖」只收外滩。

    解析器会把「不去西湖」连否定词一起捞出；D-12 用现成否定闸剔除。
    """
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")

    calls = []
    _live, _spy = _brief_must_spy(calls)
    monkeypatch.setattr(_live, "generate_session_via_trip_solver", _spy)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _engine_seam_store)
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    resp = start(
        client_for(agent),
        {
            "cities": ["上海"],
            "days": 2,
            "start_date": "2026-11-25",
            "brief": "必去外滩、不去西湖",
        },
    )
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1
    musts = calls[0]["musts"]
    assert "外滩" in musts
    # 否定的西湖不进；连否定词的短语也不进
    assert "西湖" not in musts
    assert "不去西湖" not in musts
    body = resp.json()
    assert any("已从简报带入必去" in a and "外滩" in a for a in body["assumptions"])


def test_engine_seam_brief_named_musts_dedup_wishlist(monkeypatch):
    """引擎道心愿单去重：brief 与心愿单同名只进一次 musts；该名已被
    心愿单披露覆盖，不再重复出「已从简报带入必去」（R19 反重复锚口径）。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.trip_items import TripItemService

    calls = []
    _live, _spy = _brief_must_spy(calls)
    monkeypatch.setattr(_live, "generate_session_via_trip_solver", _spy)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _engine_seam_store)
    svc = TripItemService()
    svc.create("外滩", source="chat", city="上海", owner_device_id="device-1")
    agent = PlanningAgent(StubAdapter([V0_JSON]), trip_items=svc)
    resp = start(
        client_for(agent),
        {
            "cities": ["上海"],
            "days": 2,
            "start_date": "2026-11-25",
            "brief": "必去外滩和豫园",
        },
    )
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1
    musts = calls[0]["musts"]
    assert musts.count("外滩") == 1  # 心愿单已有，brief 不重复进
    assert "豫园" in musts  # brief 独有的仍进
    body = resp.json()
    # brief 独有的豫园上「已从简报带入必去」；外滩只由心愿单披露
    assert any("已从简报带入必去" in a and "豫园" in a for a in body["assumptions"])
    assert any("已从行程中心心愿单带入必去" in a for a in body["assumptions"])


def test_legacy_lane_brief_named_musts_unchanged(monkeypatch):
    """legacy 道对照：同 brief 不被 D-12 改动影响——引擎缝未尝试、无
    「已从简报带入必去」披露（该披露属引擎承接路径），会话照常 200。"""
    monkeypatch.setenv("TRIP_SOLVER", "legacy")
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", _engine_seam_store)
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    resp = start(
        client_for(agent),
        {
            "cities": ["上海"],
            "days": 1,
            "start_date": "2026-11-25",
            "brief": "必去外滩和豫园",
        },
    )
    assert resp.status_code == 200, resp.text
    # legacy 道（1 天）可能无 assumptions 键——用 .get 兜底
    assert not any("已从简报带入必去" in a for a in resp.json().get("assumptions", []))


def test_engine_seam_brief_vs_preferences_equivalent(monkeypatch):
    """同源对照：brief 与 preferences 两条点名通道都不静默丢。

    live.py:1974 在缝内从 preferences 收点名（spy 替换掉该函数后拿不到其
    内部解析，故 preferences 道只钉缝入参一致 + 状态 200，不重复断言
    spy 的 musts）；D-12 补 brief 通道在 api 层入 musts——两道对照防
    R60 闸翻转产生行为分叉。
    """
    for field in ("brief", "preferences"):
        monkeypatch.setenv("TRIP_SOLVER", "cpsat")
        calls = []
        _live, _spy = _brief_must_spy(calls, sid=f"ts-spy-{field}")
        monkeypatch.setattr(_live, "generate_session_via_trip_solver", _spy)
        monkeypatch.setattr("app.api.plan.get_poi_detail_store", _engine_seam_store)
        agent = PlanningAgent(StubAdapter([V0_JSON]))
        resp = start(
            client_for(agent),
            {
                "cities": ["上海"],
                "days": 2,
                "start_date": "2026-11-25",
                field: "必去外滩和豫园",
            },
        )
        assert resp.status_code == 200, resp.text
        assert len(calls) == 1
        assert calls[0]["brief"] == ("必去外滩和豫园" if field == "brief" else "")
        assert calls[0]["preferences"] == (
            "必去外滩和豫园" if field == "preferences" else ""
        )
        if field == "brief":
            assert "外滩" in calls[0]["musts"]
            assert "豫园" in calls[0]["musts"]
        monkeypatch.undo()


# --- R-1（R90）：save 路径必去灰卡不冻进行程库快照 ------------------------
def test_save_demotes_untimed_must_instead_of_freezing_grey_card():
    """R-1 出口一致性：save 侧 drop 暂留的无时刻必去必须降级到 unplaced，
    不能带无时刻灰卡冻进冻结快照（GET 路径已有同款 demote，此处锁 save 侧）。"""
    from app.services.itinerary_store import ItineraryRecord

    anchor = VisitItem(
        item_id="v-anchor",
        name="外滩",
        day=1,
        city="上海",
        start_time=time(9, 0),
        end_time=time(10, 0),
    )
    must_grey = VisitItem(
        item_id="v-must-grey",
        name="颐和园",
        day=1,
        city="上海",
        must=True,
        start_time=None,
        end_time=None,
    )
    plan = ItineraryPlan(
        itinerary_id="it-r90-save",
        cities=["上海"],
        days=[DayPlan(day=1, base_city="上海", items=[anchor, must_grey])],
    )
    agent = PlanningAgent(StubAdapter([]))
    client = client_for(agent)
    store = client.app.dependency_overrides[get_plan_sessions]()
    itin_store = client.app.dependency_overrides[get_store]()
    # 预置行程库记录（save 走 upsert 分支）
    itin_store.put(
        ItineraryRecord(
            itinerary_id="it-r90-save",
            owner_device_id="device-1",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            plan=plan.model_copy(deep=True),
        )
    )
    session = PlanSession(
        session_id="ts-r90-save",
        device_id="device-1",
        cities=["上海"],
        days=1,
        must_visits=["颐和园"],
    )
    session.plan = plan
    session.state = "ready"
    store.save(session)

    resp = client.post(
        "/api/v1/plan/ts-r90-save/save",
        json={"name": "R90 save"},
        headers=DEVICE_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    # 冻结快照里：day.items 不再有无时刻必去灰卡；unplaced 里能找到它
    rec = itin_store.get("it-r90-save")
    frozen = rec.plan
    assert all(i.item_id != "v-must-grey" for i in frozen.days[0].items), (
        "无时刻必去灰卡不得冻进行程库快照"
    )
    assert any(u.name == "颐和园" for u in (frozen.unplaced or [])), (
        "必去应降级到 unplaced 可见"
    )
