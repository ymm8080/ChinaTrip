"""规划前景点清单确认轮（sites_source="plan"，2026-11-29 用户令「应该在下面的
CONVERSATION 里互动得到 CONFIRMATION」）。

覆盖：开局带 confirm_sites 才开轮（引擎入口=生产默认路径，旧路径同口径）；
清单按城市分组、确认态不带行程；没改=直接放行同一版；取消=删卡+记入排除
+撤出必去（心愿行不再回吸）；加入=按必去插位（真实 _add_must_visits 一条、
接线桩一条）；打字回答的保守读法（确认/去掉/加上/必去清单/读不出重问）；
没有可确认景点时关闸；新字段随会话 JSON 往返。
"""

from __future__ import annotations

import asyncio
import json
import types
from datetime import time

import pytest
from fastapi.testclient import TestClient
from test_plan_api import (
    DEVICE_HEADERS,
    V0_JSON,
    ExplodingAdapter,
    StubAdapter,
    client_for,
    message,
    start,
)

from app.api.plan import (
    _site_card_names,
    _site_groups_payload,
    _site_status_gate,
    get_plan_sessions,
)
from app.services.agent.plan import PlanningAgent, PlanSession
from app.services.itinerary import DayPlan, ItineraryPlan, VisitItem
from app.services.trip_items import TripItemService
from app.services.trip_orchestrator.rounds import _plan_site_names_by_city
from tests.test_wish_bind import CountingLLM, PandaStore

_SITES = ["外滩", "豫园", "故宫博物院", "天坛"]


@pytest.fixture(autouse=True)
def _post_generation_round_only(monkeypatch):
    """本模块专测「生成后确认轮」：关掉 API 层的生成前候选卡 fast path。

    2026-12-05 /plan/start 加了预确认秒级出卡（test_plan_api.py 覆盖）；
    这里继续验证首版行程已排好之后再开清单的旧轮次语义，避免两种轮次
    在同一批用例里互相顶卡。
    """
    monkeypatch.setattr(
        PlanningAgent, "open_site_list_preconfirm", lambda self, session: False
    )


class _PoolStore:
    """引擎候选池桩：top_pois_in_city 按城返回库行形状的头部/普通行。"""

    ROWS = {
        "上海": [
            {
                "name": "上海博物馆",
                "city": "上海",
                "category": "attraction",
                "source": "tripadvisor",
                "tags": ["lp", "viator"],
                "_tier": 0,
                "rating": 4.7,
            },
            {
                "name": "南京路步行街",
                "city": "上海",
                "category": "attraction",
                "source": "amap",
                "tags": [],
                "_tier": None,
                "rating": 4.5,
            },
        ],
        "北京": [
            {
                "name": "八达岭长城",
                "city": "北京",
                "category": "attraction",
                "source": "tripadvisor",
                "tags": ["lp", "viator"],
                "_tier": 1,
                "rating": 4.7,
            },
        ],
    }

    def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
        return [dict(r) for r in self.ROWS.get(city, [])][:limit]

    def display_names_en(self, names):
        return {}

    def candidate_by_name(self, city, name):
        return None

    def match_text_names(self, city, text, *, limit=8):
        return []


def _seam_plan():
    # 带时刻：出站会剔除无时刻的非钉住卡（2026-11-13 既有规则），桩也要像真盘
    def sight(iid, name, city, day, start, end):
        return VisitItem(
            item_id=iid,
            name=name,
            city=city,
            day=day,
            category="sight",
            duration_minutes=90,
            start_time=start,
            end_time=end,
        )

    def meal(iid, city, day, start, end):
        return VisitItem(
            item_id=iid,
            name="午餐",
            city=city,
            day=day,
            category="food",
            duration_minutes=60,
            start_time=start,
            end_time=end,
        )

    return ItineraryPlan(
        itinerary_id="it-sitelist",
        cities=["上海", "北京"],
        days=[
            DayPlan(
                day=1,
                base_city="上海",
                items=[
                    sight("v1", "外滩", "上海", 1, time(9, 0), time(10, 30)),
                    sight("v2", "豫园", "上海", 1, time(10, 30), time(12, 0)),
                    meal("food-1", "上海", 1, time(12, 0), time(13, 0)),
                ],
            ),
            DayPlan(
                day=2,
                base_city="北京",
                items=[
                    sight("v3", "故宫博物院", "北京", 2, time(9, 0), time(10, 30)),
                    sight("v4", "天坛", "北京", 2, time(11, 0), time(12, 30)),
                ],
            ),
        ],
    )


def _seam_client(monkeypatch, *, llm=None, plan=None, trip_items=None):
    """生产默认路径：api 引擎缝（引擎本体换成桩，直接给一份已排好的行程）。"""
    monkeypatch.setenv("TRIP_SOLVER", "cpsat")
    from app.services.trip_solver import live as live_mod

    pool = _PoolStore()
    made: list = []

    def _spy(**kw):
        s = PlanSession(
            session_id="ts-sitelist",
            device_id=kw["device_id"],
            cities=list(kw["cities"]),
            days=int(kw["days"]),
            start_date=kw.get("start_date"),
        )
        s.plan = plan if plan is not None else _seam_plan()
        s.state = "ready"
        made.append(s)
        return s, None

    monkeypatch.setattr(live_mod, "generate_session_via_trip_solver", _spy)
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", lambda: pool)
    agent = PlanningAgent(
        llm if llm is not None else StubAdapter([]),
        poi_details=pool,
        trip_items=trip_items,
    )
    return client_for(agent), made, agent


def _session_of(client: TestClient, sid: str) -> PlanSession:
    store = client.app.dependency_overrides[get_plan_sessions]()
    return store.get(sid, device_id=DEVICE_HEADERS["X-Device-ID"])


def _visit_names(plan) -> list[str]:
    """响应/会话里的景点名（餐卡、酒店卡、交通卡、合成卡除外，按行程序）。"""
    out = []
    days = plan["days"] if isinstance(plan, dict) else plan.days
    for day in days:
        items = day["items"] if isinstance(day, dict) else day.items
        for item in items:
            if isinstance(item, dict):
                if item.get("category") in ("food", "hotel", "transfer"):
                    continue
                if item.get("synthetic"):
                    continue
                out.append(item["name"])
            elif isinstance(item, VisitItem) and not item.synthetic:
                if (item.category or "") in ("food", "hotel", "transfer"):
                    continue
                out.append(item.name)
    return out


def _confirm(client: TestClient, sid: str, mandatory: list[str]):
    return client.post(
        f"/api/v1/plan/{sid}/sites/confirm",
        json={"mandatory": mandatory},
        headers=DEVICE_HEADERS,
    )


def _open_round(monkeypatch, *, llm=None):
    client, _made, agent = _seam_client(monkeypatch, llm=llm)
    body = start(
        client, {"cities": ["上海", "北京"], "days": 2, "confirm_sites": True}
    ).json()
    assert body["state"] == "site_confirm", body
    return client, body, agent


# --- 开轮 -------------------------------------------------------------------


def test_engine_start_with_flag_opens_site_list_round(monkeypatch):
    """带开关开局：引擎出完首版行程后先出清单（按城市分组），响应不带行程。"""
    client, made, _agent = _seam_client(monkeypatch)
    r = start(client, {"cities": ["上海", "北京"], "days": 2, "confirm_sites": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "site_confirm"
    assert body["sites_source"] == "plan"
    assert body["sites"] == _SITES
    assert body["site_groups"] == [
        # 备选＝候选池同源的头部景点优先、不足按池序补齐（每城至多 12 个）；
        # 心愿面（2026-12-03）无行程外心愿行时为空表；wants（用户点名的
        # 已排景点，2026-12-04）无必去/自建时为空表
        {
            "city": "上海",
            "wants": [],
            "sites": ["外滩", "豫园"],
            "wishes": [],
            "alts": ["上海博物馆", "南京路步行街"],
        },
        {
            "city": "北京",
            "wants": [],
            "sites": ["故宫博物院", "天坛"],
            "wishes": [],
            "alts": ["八达岭长城"],
        },
    ]
    # 每城容量=城基准天数×4（cp-sat 同口径），卡上给「还能加几个」
    assert body["site_capacity"] == {"上海": 4, "北京": 4}
    assert "plan" not in body
    assert "先按你的天数排了一版行程" in body["reply"]
    assert body["site_cities"]["八达岭长城"] == "北京"
    assert body["site_kinds"]["上海博物馆"] == "sight"
    s = _session_of(client, body["session_id"])
    assert s.confirm_sites is True
    assert s.sites_confirmed is False
    assert made and made[0].state == "site_confirm"


def test_engine_start_without_flag_serves_plan_directly(monkeypatch):
    """不带开关（旧调用方/直连接口）：行为零变化，直接出行程。"""
    client, made, _agent = _seam_client(monkeypatch)
    body = start(client, {"cities": ["上海", "北京"], "days": 2}).json()
    assert body["state"] == "ready"
    assert "site_groups" not in body
    assert _visit_names(body["plan"]) == _SITES
    s = _session_of(client, body["session_id"])
    assert s.confirm_sites is False
    assert s.state == "ready"
    assert made and made[0].state == "ready"


def test_plan_without_confirmable_sites_closes_the_round(monkeypatch):
    """只有餐卡的行程没有可确认项：不开轮，且关闸不再重开。"""
    plan = ItineraryPlan(
        itinerary_id="it-meal-only",
        cities=["上海"],
        days=[
            DayPlan(
                day=1,
                base_city="上海",
                items=[
                    VisitItem(
                        item_id="food-1",
                        name="午餐",
                        city="上海",
                        day=1,
                        category="food",
                    )
                ],
            )
        ],
    )
    client, made, _agent = _seam_client(monkeypatch, plan=plan)
    body = start(client, {"cities": ["上海"], "days": 1, "confirm_sites": True}).json()
    assert body["state"] == "ready"
    assert body["plan"]
    assert "site_groups" not in body
    assert made[0].sites_confirmed is True


def test_legacy_start_opens_round_and_confirm_serves_plan(monkeypatch):
    """旧路径开局同口径：引擎未承接时 legacy 出的首版行程也先出清单。"""
    agent = PlanningAgent(StubAdapter([V0_JSON]))
    client = client_for(agent)
    body = start(
        client,
        {"cities": ["杭州"], "days": 2, "preferences": "博物馆", "confirm_sites": True},
    ).json()
    assert body["state"] == "site_confirm", body
    assert body["sites_source"] == "plan"
    assert body["sites"]
    assert [g["city"] for g in body["site_groups"]] == ["杭州"]
    assert body["sites"] == [
        name for group in body["site_groups"] for name in group["sites"]
    ]
    sid = body["session_id"]
    assert body["sites"] == _visit_names(_session_of(client, sid).plan)
    out = _confirm(client, sid, body["sites"]).json()
    assert out["state"] == "ready"
    assert body["sites"] == _visit_names(_session_of(client, sid).plan)


def test_plan_arriving_via_clarify_answer_also_opens_round(monkeypatch):
    """开局信息不足先追问：补答后出首版行程的那一回合同样先出清单。"""
    agent = PlanningAgent(StubAdapter([V0_JSON, V0_JSON]))
    client = client_for(agent)
    body = start(client, {"confirm_sites": True}).json()
    assert body["state"] == "clarify"
    out = message(client, body["session_id"], "杭州 2 天").json()
    assert out["state"] == "site_confirm", out
    assert out["sites_source"] == "plan"
    assert out["sites"], out
    assert [g["city"] for g in out["site_groups"]] == ["杭州"]


# --- 确认 -------------------------------------------------------------------


def test_confirm_unchanged_serves_the_same_plan_and_never_reopens(monkeypatch):
    """没改任何项：直接放行已排好的那版；之后读接口不再重开清单轮。"""
    client, body, _agent = _open_round(monkeypatch)
    sid = body["session_id"]
    r = _confirm(client, sid, body["sites"])
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["state"] == "ready"
    assert _visit_names(out["plan"]) == _SITES
    assert "好的，就按这版行程走" in out["reply"]
    s = _session_of(client, sid)
    assert s.sites_confirmed is True
    assert s.pending_sites == []
    assert s.avoid_sites == []
    g = client.get(f"/api/v1/plan/{sid}", headers=DEVICE_HEADERS)
    assert g.status_code == 200, g.text
    assert g.json()["state"] == "ready"
    assert "site_groups" not in g.json()


def test_confirm_untick_removes_card_and_records_avoid(monkeypatch):
    """点掉一个景点：从行程删卡、记入排除、撤出必去；其余卡不动。"""
    client, body, _agent = _open_round(monkeypatch)
    sid = body["session_id"]
    s = _session_of(client, sid)
    s.must_visits = ["天坛"]  # 心愿单带入的必去，用户在清单里点掉
    store = client.app.dependency_overrides[get_plan_sessions]()
    store.save(s)
    r = _confirm(client, sid, ["外滩", "豫园", "故宫博物院"])
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["state"] == "ready"
    assert _visit_names(out["plan"]) == ["外滩", "豫园", "故宫博物院"]
    assert "去掉 天坛" in out["reply"]
    s = _session_of(client, sid)
    assert "天坛" in s.avoid_sites
    assert "天坛" not in s.must_visits
    assert s.sites_confirmed is True


def test_unticked_wish_row_is_not_reabsorbed_as_must(monkeypatch):
    """点掉=本次行程明确不要：心愿单里的同名行不再吸收成必去（否则重排回魂）；
    没被排除的心愿照常吸收。"""
    svc = TripItemService()
    svc.create("天坛", source="chat", city="北京", owner_device_id="device-1")
    agent = PlanningAgent(StubAdapter([]), trip_items=svc)
    session = PlanSession(
        session_id="s-wish",
        device_id="device-1",
        cities=["北京"],
        days=1,
        avoid_sites=["天坛"],
    )
    absorbed, _notes = asyncio.run(agent._absorb_wishlist(session))
    assert absorbed == []
    assert "天坛" not in session.must_visits
    svc.create("故宫博物院", source="chat", city="北京", owner_device_id="device-1")
    absorbed, _notes = asyncio.run(agent._absorb_wishlist(session))
    assert "故宫博物院" in absorbed
    assert "天坛" not in session.must_visits


def test_confirm_add_alt_rides_add_must_visits(monkeypatch):
    """点选「未纳入」里的备选：按必去交给加必去通道插进现有行程。"""
    client, body, agent = _open_round(monkeypatch)
    calls: list = []

    async def _fake_add(session, names, **kw):
        calls.append((list(names), kw))
        for i, name in enumerate(names):
            session.plan.days[1].items.append(
                VisitItem(
                    item_id=f"alt-{i}",
                    name=name,
                    city="北京",
                    day=2,
                    category="sight",
                    duration_minutes=90,
                    start_time=time(14, 0),
                    end_time=time(15, 30),
                )
            )
        # 引擎编辑重排有空位会顺手补候选（线上实录）——其中两个正是卡片上
        # 「未纳入」里用户没勾的
        for i, filler in enumerate(("南京东路步行街", "田子坊")):
            session.plan.days[1].items.append(
                VisitItem(
                    item_id=f"fill-{i}",
                    name=filler,
                    city="上海",
                    day=2,
                    category="sight",
                    duration_minutes=60,
                    start_time=time(16, 0),
                    end_time=time(17, 0),
                )
            )
        session.state = "ready"
        return session, None, ""

    monkeypatch.setattr(agent, "_add_must_visits", _fake_add)
    out = _confirm(client, body["session_id"], [*_SITES, "八达岭长城"]).json()
    assert out["state"] == "ready"
    assert calls == [(["八达岭长城"], {"far_check": False})]
    assert _visit_names(out["plan"]) == [*_SITES, "八达岭长城"]
    assert "加入 八达岭长城" in out["reply"]
    # 重排顺手补进来的候选不在确认清单里：去掉并说明；不记入「不想去」
    assert "不在你确认的清单里，已去掉" in out["reply"]
    s = _session_of(client, body["session_id"])
    assert "八达岭长城" in s.must_visits
    assert s.avoid_sites == []


def test_confirm_reports_names_outside_the_list():
    """清单外的名字不静默吞掉：披露「未做调整」。"""
    agent = PlanningAgent(StubAdapter([]), poi_details=_PoolStore())
    session = PlanSession(session_id="s-out", device_id="d", cities=["上海"], days=1)
    session.pending_sites = ["外滩"]
    session.pending_sites_source = "plan"
    session.state = "site_confirm"
    session, reply, _change = asyncio.run(
        agent._confirm_plan_sites(session, ["外滩", "不存在的地方"])
    )
    assert "不存在的地方" in reply
    assert "未做调整" in reply


# --- 打字回答的保守读法 -------------------------------------------------------


def test_typed_confirm_text_serves_plan_as_is(monkeypatch):
    client, body, _agent = _open_round(monkeypatch)
    out = message(client, body["session_id"], "确认").json()
    assert out["state"] == "ready"
    assert _visit_names(out["plan"]) == _SITES


def test_typed_drop_only_drops_the_named_site(monkeypatch):
    client, body, _agent = _open_round(monkeypatch)
    out = message(client, body["session_id"], "去掉天坛，别的都要").json()
    assert out["state"] == "ready"
    assert _visit_names(out["plan"]) == ["外滩", "豫园", "故宫博物院"]
    assert _session_of(client, body["session_id"]).avoid_sites == ["天坛"]


def test_typed_add_is_additive_not_a_redefinition(monkeypatch):
    """「加上 X」只加入点到的备选——其余景点必须原样保留（误判成重新点名
    会把整盘景点当取消删掉）。"""
    client, body, agent = _open_round(monkeypatch)

    async def _fake_add(session, names, **kw):
        session.plan.days[1].items.append(
            VisitItem(
                item_id="alt-0",
                name=names[0],
                city="北京",
                day=2,
                category="sight",
                start_time=time(14, 0),
                end_time=time(15, 30),
            )
        )
        session.state = "ready"
        return session, None, ""

    monkeypatch.setattr(agent, "_add_must_visits", _fake_add)
    out = message(client, body["session_id"], "加上八达岭长城").json()
    assert out["state"] == "ready"
    assert _visit_names(out["plan"]) == [*_SITES, "八达岭长城"]
    assert _session_of(client, body["session_id"]).avoid_sites == []


def test_typed_must_list_redefines_the_whole_list(monkeypatch):
    """「必去：A、B」= 重新点名整份保留清单，没提到的按取消。"""
    client, body, _agent = _open_round(monkeypatch)
    out = message(client, body["session_id"], "必去：外滩、故宫博物院").json()
    assert out["state"] == "ready"
    assert _visit_names(out["plan"]) == ["外滩", "故宫博物院"]
    assert sorted(_session_of(client, body["session_id"]).avoid_sites) == [
        "天坛",
        "豫园",
    ]


def test_typed_gibberish_reasks_and_keeps_round_open(monkeypatch):
    """读不出就重问：整轮保持打开，行程不出、清单不清空。"""
    client, body, _agent = _open_round(monkeypatch, llm=ExplodingAdapter())
    out = message(client, body["session_id"], "今天天气怎么样").json()
    assert out["state"] == "site_confirm"
    assert out["sites_source"] == "plan"
    assert out["sites"] == _SITES
    assert "没认出你的选择" in out["reply"]
    assert "plan" not in out
    s = _session_of(client, body["session_id"])
    assert s.sites_confirmed is False
    assert s.avoid_sites == []


# --- 真实加必去通道 + 纯函数 ---------------------------------------------------


class _AltStore(PandaStore):
    """熊猫场景桩 + 一行库内可查的备选（武侯祠）。"""

    def search_keyword(self, city, tokens, *, limit=5):
        rows = super().search_keyword(city, tokens, limit=limit)
        for token in tokens or []:
            if token == "武侯祠":
                rows.append(
                    {
                        "source_poi_id": "WH01",
                        "name": "武侯祠",
                        "city": "成都",
                        "category": "attraction",
                        "opening_hours": "08:00-20:00",
                        "source": "amap",
                        "rating": 4.5,
                        "rating_count": 50000,
                        "tags": [],
                        "suggested_duration_min": 90,
                        "location": (104.043, 30.645),
                    }
                )
        return rows[:limit]


def test_added_alt_goes_through_real_add_must_visits(monkeypatch):
    """加入备选走真实 _add_must_visits：库内精确命中 → 插进现有行程。"""
    monkeypatch.setenv("PLAN_SELECT_MODE", "algorithm")
    store = _AltStore()
    agent = PlanningAgent(
        CountingLLM(),
        trip_items=TripItemService(),
        poi_details=store,
        auto_restaurants=False,
    )
    session = asyncio.run(
        agent.start(device_id="d1", cities=["成都"], days=2, preferences="随便")
    )
    session.confirm_sites = True
    assert agent.open_site_list_confirm(session) is True
    assert session.state == "site_confirm"
    kept = list(session.pending_sites)
    assert kept
    assert {"成都大熊猫繁育研究基地", "宽窄巷子"} >= set(kept)
    session.pending_site_alts = {"成都": ["武侯祠"]}
    session, reply, _change = asyncio.run(
        agent._confirm_plan_sites(session, [*kept, "武侯祠"])
    )
    assert session.state == "ready"
    names = [v.name for v in _plan_visits(session)]
    assert "武侯祠" in names
    assert all(name in names for name in kept)
    assert "武侯祠" in session.must_visits
    assert "加入 武侯祠" in reply


def _plan_visits(session):
    return [
        item
        for day in session.plan.days
        for item in day.items
        if isinstance(item, VisitItem)
    ]


def test_plan_site_names_by_city_skips_non_site_cards():
    """清单只收景点：餐卡/酒店卡/交通卡/合成桥卡不进，顺序按行程。"""
    plan = ItineraryPlan(
        itinerary_id="it-x",
        cities=["上海"],
        days=[
            DayPlan(
                day=1,
                base_city="上海",
                items=[
                    VisitItem(
                        item_id="hotel-morning-1",
                        name="从酒店出发",
                        city="上海",
                        day=1,
                        category="hotel",
                    ),
                    VisitItem(
                        item_id="v1", name="外滩", city="上海", day=1, category="sight"
                    ),
                    VisitItem(
                        item_id="food-1",
                        name="午餐",
                        city="上海",
                        day=1,
                        category="food",
                    ),
                    VisitItem(
                        item_id="leg-bridge-2",
                        name="前往下一站",
                        city="上海",
                        day=1,
                        category="transfer",
                        synthetic=True,
                    ),
                    VisitItem(
                        item_id="v2",
                        name="豫园",
                        city="上海",
                        day=1,
                        category="attraction",
                    ),
                    VisitItem(
                        item_id="hotel-night-1",
                        name="入住",
                        city="上海",
                        day=1,
                        category=None,
                    ),
                ],
            )
        ],
    )
    assert _plan_site_names_by_city(plan) == {"上海": ["外滩", "豫园"]}


def test_site_list_alts_prefers_headliners_and_skips_blocked(monkeypatch):
    """备选：头部景点排前；已在行程/必去/排除/心愿面的不列；行程里没有该城
    景点就不列；每城至多 12 个（候选量与引擎候选数对齐）；库不可用为空。"""
    agent = PlanningAgent(StubAdapter([]), poi_details=_PoolStore())
    session = PlanSession(
        session_id="s-alts",
        device_id="d",
        cities=["上海", "北京"],
        days=2,
        must_visits=["南京路步行街"],
        avoid_sites=["八达岭长城"],
    )
    assert agent._site_list_alts(session, {"上海": ["外滩"]}) == {
        "上海": ["上海博物馆"]
    }
    assert agent._site_list_alts(session, {"苏州": ["拙政园"]}) == {}

    class _Many(_PoolStore):
        ROWS = {
            "上海": [
                {"name": f"景点{i}", "city": "上海", "category": "attraction"}
                for i in range(6)
            ]
            + [
                {
                    "name": "头部景点",
                    "city": "上海",
                    "category": "attraction",
                    "source": "tripadvisor",
                    "tags": ["lp", "viator"],
                    "_tier": 0,
                }
            ]
        }

    many = PlanningAgent(StubAdapter([]), poi_details=_Many())
    alts = many._site_list_alts(
        PlanSession(session_id="s", device_id="d", cities=["上海"], days=1),
        {"上海": ["外滩"]},
    )
    assert alts == {"上海": ["头部景点", *[f"景点{i}" for i in range(6)]]}
    # 心愿面的点不与备选重复（extra_blocked）
    assert many._site_list_alts(
        PlanSession(session_id="s", device_id="d", cities=["上海"], days=1),
        {"上海": ["外滩"]},
        extra_blocked=["景点0"],
    ) == {"上海": ["头部景点", "景点1", "景点2", "景点3", "景点4", "景点5"]}

    monkeypatch.setattr(agent, "_poi_details", None)
    assert agent._site_list_alts(session, {"上海": ["外滩"]}) == {}


def test_new_fields_survive_session_json_round_trip():
    """新字段随会话 JSON 持久化往返；旧会话（无这些字段）落默认值。"""
    s = PlanSession(
        session_id="s",
        device_id="d",
        confirm_sites=True,
        sites_confirmed=True,
        pending_site_alts={"北京": ["八达岭长城"]},
        pending_site_wishes={"北京": ["恭王府"]},
    )
    back = PlanSession.model_validate_json(s.model_dump_json())
    assert back.confirm_sites is True
    assert back.sites_confirmed is True
    assert back.pending_site_alts == {"北京": ["八达岭长城"]}
    assert back.pending_site_wishes == {"北京": ["恭王府"]}
    old = PlanSession.model_validate_json(
        json.dumps({"session_id": "s", "device_id": "d"})
    )
    assert old.confirm_sites is False
    assert old.sites_confirmed is False
    assert old.pending_site_alts == {}
    assert old.pending_site_wishes == {}


def test_image_sent_during_plan_round_does_not_hijack_it(monkeypatch):
    """清单卡开着时发图片：清单轮按原样收口，图片读出的新地点走图片确认轮
    ——确认后只把点选的按必去加入，不把整盘景点钉成必去，清单卡也不再弹。"""
    client, body, agent = _open_round(monkeypatch)
    sid = body["session_id"]
    calls: list = []

    async def _fake_add(session, names, **kw):
        calls.append(list(names))
        session.state = "ready"
        return session, None, ""

    monkeypatch.setattr(agent, "_add_must_visits", _fake_add)

    async def _fake_image_sites(images, pool):
        return [("迪士尼乐园", "sight", "上海")], []

    monkeypatch.setattr(agent, "_image_sites", _fake_image_sites)
    r = client.post(
        f"/api/v1/plan/{sid}/images",
        files={"files": ("notes.png", b"\x89PNG", "image/png")},
        headers=DEVICE_HEADERS,
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["state"] == "site_confirm"
    assert out["sites_source"] == "image"
    assert out["sites"] == ["迪士尼乐园"]
    s = _session_of(client, sid)
    assert s.sites_confirmed is True
    assert s.pending_site_alts == {}
    out = _confirm(client, sid, ["迪士尼乐园"]).json()
    assert out["state"] == "ready"
    assert calls == [["迪士尼乐园"]]
    s = _session_of(client, sid)
    assert s.must_visits == ["迪士尼乐园"]
    assert not any(getattr(i, "pinned", False) for i in _plan_visits(s))


def test_typed_optional_only_list_reasks_and_drops_nothing(monkeypatch):
    """「可选：外滩」只写可选、没点必去：不猜，重问且整轮保持打开——绝不能
    当成「其余全取消」把景点删掉。"""
    client, body, _agent = _open_round(monkeypatch)
    out = message(client, body["session_id"], "可选：外滩").json()
    assert out["state"] == "site_confirm"
    assert out["sites"] == _SITES
    s = _session_of(client, body["session_id"])
    assert s.avoid_sites == []
    assert s.sites_confirmed is False


def test_typed_llm_named_sites_are_additive_not_a_redefinition(monkeypatch):
    """「八达岭长城必去」经 LLM 读出名单：按追加理解——只加入点到的备选，
    绝不把其余景点当取消。"""
    llm = StubAdapter([json.dumps({"mandatory": ["八达岭长城"], "optional": []})])
    client, body, agent = _open_round(monkeypatch, llm=llm)

    async def _fake_add(session, names, **kw):
        session.plan.days[1].items.append(
            VisitItem(
                item_id="alt-0",
                name=names[0],
                city="北京",
                day=2,
                category="sight",
                start_time=time(14, 0),
                end_time=time(15, 30),
            )
        )
        session.state = "ready"
        return session, None, ""

    monkeypatch.setattr(agent, "_add_must_visits", _fake_add)
    out = message(client, body["session_id"], "八达岭长城必去").json()
    assert out["state"] == "ready"
    assert _visit_names(out["plan"]) == [*_SITES, "八达岭长城"]
    assert _session_of(client, body["session_id"]).avoid_sites == []


def test_typed_do_not_add_never_adds(monkeypatch):
    """「不加入八达岭长城」：取消语义优先于追加语义，行程原样、备选不加入。"""
    client, body, _agent = _open_round(monkeypatch)
    out = message(client, body["session_id"], "不加入八达岭长城").json()
    assert out["state"] == "ready"
    assert _visit_names(out["plan"]) == _SITES
    s = _session_of(client, body["session_id"])
    assert "八达岭长城" not in s.must_visits
    assert s.avoid_sites == []


def test_avoided_night_cruise_is_not_resurrected_by_deep_scan():
    """线上实录（杭州 2 天）：清单里点掉「富春江夜游」后触发重排，行程里它又
    回来了、还带着「必去」标记。根因=引擎的夜游/游船升格在池内找不到游船行
    时做池外补扫，补扫不看排除名单，把用户刚排除的游船行当「必去级」候选
    强行追加。排除判据必须与候选池过滤同口径。"""
    from app.services.trip_solver.live import snapshot_from_request
    from tests.test_r60_engine_cruise_wish import (
        _cruise_row,
        _plains,
        _pool_store,
    )

    name = "黄浦江游览（东方明珠码头）"
    rows = _plains(n=20) + [_cruise_row()]
    snap = snapshot_from_request(
        cities=["上海"],
        days=2,
        start_date="2026-12-05",
        musts=[],
        store=_pool_store(rows),
        avoid=[name],
    )
    assert name not in [w.name for w in snap.request.wishes]
    assert name not in [c.name for c in snap.candidates]


# --- 城市名归一：西安/西安市 同城两组（2026-11-30 用户实测）-------------------


def test_plan_site_names_by_city_merges_shi_suffix_cities():
    """行程卡城市「西安/西安市」混写（引擎补点卡带库行原文）→ 分组同键合并。"""
    plan = ItineraryPlan(
        itinerary_id="it-xian",
        cities=["西安"],
        days=[
            DayPlan(
                day=1,
                base_city="西安",
                items=[
                    VisitItem(
                        item_id="v1",
                        name="秦始皇兵马俑博物馆",
                        city="西安市",
                        day=1,
                        category="sight",
                    ),
                    VisitItem(
                        item_id="v2",
                        name="大雁塔",
                        city="西安",
                        day=1,
                        category="sight",
                    ),
                ],
            )
        ],
    )
    assert _plan_site_names_by_city(plan) == {"西安": ["秦始皇兵马俑博物馆", "大雁塔"]}


def test_site_groups_payload_merges_mixed_city_forms_and_alts_keys():
    """出站分组按规范城市键合并；备选/心愿键带「市」尾（存量会话）也对得上。"""
    from app.api.plan import _site_groups_payload

    session = PlanSession(
        session_id="s-xian",
        device_id="d",
        cities=["西安"],
        days=2,
        pending_sites=["秦始皇兵马俑博物馆", "大雁塔"],
        site_cities={"秦始皇兵马俑博物馆": "西安市", "大雁塔": "西安"},
        pending_site_alts={"西安市": ["华清宫"]},
        pending_site_wishes={"西安市": ["大唐不夜城"]},
    )
    assert _site_groups_payload(session) == [
        {
            "city": "西安",
            "wants": [],
            "sites": ["秦始皇兵马俑博物馆", "大雁塔"],
            "wishes": ["大唐不夜城"],
            "alts": ["华清宫"],
        }
    ]


def test_site_list_alts_keys_are_canonical():
    """备选键=规范城市形——session.cities 带「市」尾也不裂出新组。"""

    class _ShiPool:
        ROWS = {
            "西安市": [
                {
                    "name": "华清宫",
                    "city": "西安市",
                    "category": "attraction",
                    "source": "tripadvisor",
                    "tags": ["lp"],
                    "_tier": 0,
                    "rating": 4.8,
                }
            ]
        }

        def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
            return [dict(r) for r in self.ROWS.get(city, [])][:limit]

    agent = PlanningAgent(StubAdapter([]), poi_details=_ShiPool())
    session = PlanSession(
        session_id="s-alts2", device_id="d", cities=["西安市"], days=1
    )
    assert agent._site_list_alts(session, {"西安市": ["兵马俑"]}) == {
        "西安": ["华清宫"]
    }


def test_confirm_card_payload_canonicalizes_mixed_card_cities(monkeypatch):
    """开轮响应：site_groups 单组、site_cities 值规范形（详情查询键稳定）。"""
    plan = ItineraryPlan(
        itinerary_id="it-xian2",
        cities=["西安"],
        days=[
            DayPlan(
                day=1,
                base_city="西安",
                items=[
                    VisitItem(
                        item_id="v1",
                        name="秦始皇兵马俑博物馆",
                        city="西安市",
                        day=1,
                        category="sight",
                    ),
                    VisitItem(
                        item_id="v2",
                        name="大雁塔",
                        city="西安",
                        day=1,
                        category="sight",
                    ),
                ],
            )
        ],
    )
    client, _made, _agent = _seam_client(monkeypatch, plan=plan)
    body = start(client, {"cities": ["西安"], "days": 1, "confirm_sites": True}).json()
    assert body["state"] == "site_confirm", body
    assert [g["city"] for g in body["site_groups"]] == ["西安"]
    assert body["site_groups"][0]["sites"] == ["秦始皇兵马俑博物馆", "大雁塔"]
    assert set(body["site_cities"].values()) == {"西安"}


# --- 2026-12-03 四改：心愿单面 / 候选量 / 每城补充输入 / 容量扣减 -------------


def test_card_reads_wishlist_rows_of_trip_cities(monkeypatch):
    """①读心愿单：本行程城市里没排上的心愿行上卡（默认预选），行程外城市
    的心愿不列；已在清单里的不重复列。"""
    svc = TripItemService()
    svc.create("田子坊", source="chat", city="上海", owner_device_id="device-1")
    svc.create("宽窄巷子", source="chat", city="成都", owner_device_id="device-1")
    client, _made, _agent = _seam_client(monkeypatch, trip_items=svc)
    body = start(
        client, {"cities": ["上海", "北京"], "days": 2, "confirm_sites": True}
    ).json()
    assert body["state"] == "site_confirm", body
    groups = {g["city"]: g for g in body["site_groups"]}
    assert groups["上海"]["wishes"] == ["田子坊"]
    assert groups["北京"]["wishes"] == []
    # 心愿面的点同样带城市/类别映射（chips 悬停简介与加入时按城择日）
    assert body["site_cities"]["田子坊"] == "上海"
    assert body["site_kinds"]["田子坊"] == "sight"
    # 备选与心愿面互斥：未纳入里不再重复出现田子坊
    assert "田子坊" not in groups["上海"]["alts"]


def test_wish_row_already_on_plan_is_not_double_listed(monkeypatch):
    """心愿行已排进行程并被吸收成必去：按 2026-12-04 二令只出现在「❤️ 心愿单」
    面（不再冒充对话框点名的 wants）——不重复计数，也不占用顶排。"""
    svc = TripItemService()
    svc.create("外滩", source="chat", city="上海", owner_device_id="device-1")
    client, _made, _agent = _seam_client(monkeypatch, trip_items=svc)
    body = start(
        client, {"cities": ["上海", "北京"], "days": 2, "confirm_sites": True}
    ).json()
    groups = {g["city"]: g for g in body["site_groups"]}
    assert groups["上海"]["wishes"] == ["外滩"]
    assert "外滩" not in groups["上海"]["wants"]
    assert "外滩" not in groups["上海"]["sites"]
    on_card = [
        *groups["上海"]["wants"],
        *groups["上海"]["wishes"],
        *groups["上海"]["sites"],
    ]
    assert on_card.count("外滩") == 1


def test_confirm_wish_names_ride_as_added_musts(monkeypatch):
    """心愿面默认预选：确认时按必去加入（心愿=用户自己的意图）。"""
    svc = TripItemService()
    svc.create("田子坊", source="chat", city="上海", owner_device_id="device-1")
    client, _made, agent = _seam_client(monkeypatch, trip_items=svc)
    body = start(
        client, {"cities": ["上海", "北京"], "days": 2, "confirm_sites": True}
    ).json()
    calls: list = []

    async def _fake_add(session, names, **kw):
        calls.append(list(names))
        session.state = "ready"
        return session, None, ""

    monkeypatch.setattr(agent, "_add_must_visits", _fake_add)
    _confirm(client, body["session_id"], [*body["sites"], "田子坊"]).json()
    assert calls == [["田子坊"]]
    assert "田子坊" in _session_of(client, body["session_id"]).must_visits


def test_confirm_extra_city_names_join_the_pick(monkeypatch):
    """③每城补充输入框：填的名字按城市回传，落城市映射后当必去加入——
    不再被「不在这次清单里」丢掉。"""
    client, body, agent = _open_round(monkeypatch)
    calls: list = []

    async def _fake_add(session, names, **kw):
        calls.append(list(names))
        session.state = "ready"
        return session, None, ""

    monkeypatch.setattr(agent, "_add_must_visits", _fake_add)
    r = client.post(
        f"/api/v1/plan/{body['session_id']}/sites/confirm",
        json={
            "mandatory": [*body["sites"], "M50创意园"],
            "extra": {"上海": ["M50创意园"]},
        },
        headers=DEVICE_HEADERS,
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert calls == [["M50创意园"]]
    s = _session_of(client, body["session_id"])
    assert s.site_cities["M50创意园"] == "上海"
    assert "加入 M50创意园" in out["reply"]
    assert "不在这次清单里" not in out["reply"]


def test_manual_extras_outrank_scheduled_and_displace_them(monkeypatch):
    """优先级（2026-12-04 用户令）：手填/对话输入 > 心愿单 > 已排 > 备选。
    上海 1 天×4 个、已排 2 个、手填 3 个 → 手填全进，挤掉一个已排景点；
    让位的只删卡、不记「不想去」（用户没拒绝它，只是这次排不下）。"""
    client, body, agent = _open_round(monkeypatch)
    assert body["site_capacity"]["上海"] == 4
    calls: list = []

    async def _fake_add(session, names, **kw):
        calls.append(list(names))
        session.state = "ready"
        return session, None, ""

    monkeypatch.setattr(agent, "_add_must_visits", _fake_add)
    extras = ["M50创意园", "武康路", "思南公馆"]
    r = client.post(
        f"/api/v1/plan/{body['session_id']}/sites/confirm",
        json={
            "mandatory": [*body["sites"], *extras],
            "extra": {"上海": extras},
        },
        headers=DEVICE_HEADERS,
    )
    assert r.status_code == 200, r.text
    out = r.json()
    # 手填 3 个全保，已排只剩第一个，第二个让位
    assert calls == [extras]
    assert "安排容量不够" in out["reply"]
    assert "上海 本次可排 4 个" in out["reply"]
    assert "按优先级保留（手填·对话框点名 > 心愿单 > 已排 > 备选）" in out["reply"]
    assert "已排景点让位——豫园" in out["reply"]
    assert "这次多勾的" not in out["reply"]
    names = _visit_names(out["plan"])
    assert "外滩" in names and "豫园" not in names
    s = _session_of(client, body["session_id"])
    assert "豫园" not in s.must_visits
    # 让位 ≠ 不想去：不能进排除项，否则下次重排永远排不回来
    assert "豫园" not in (s.avoid_sites or [])


def test_dialog_named_must_outranks_wishlist_and_scheduled(monkeypatch):
    """对话框点名的点（must_visits）虽已排，仍属最高档：上海 cap 4、已排 2
    （外滩是点名要的）+ 心愿 3 → 保留 外滩 + 3 个心愿，让位的是普通已排
    （豫园），不是点名要的外滩。"""
    client, body, agent = _open_round(monkeypatch)
    store = client.app.dependency_overrides[get_plan_sessions]()
    s = store.get(body["session_id"], device_id=DEVICE_HEADERS["X-Device-ID"])
    s.must_visits = ["外滩"]
    s.pending_site_wishes = {"上海": ["田子坊", "武康路", "M50创意园"]}
    for n, city in (("田子坊", "上海"), ("武康路", "上海"), ("M50创意园", "上海")):
        s.site_cities.setdefault(n, city)
        s.site_kinds.setdefault(n, "sight")
    store.save(s)
    calls: list = []

    async def _fake_add(session, names, **kw):
        calls.append(list(names))
        session.state = "ready"
        return session, None, ""

    monkeypatch.setattr(agent, "_add_must_visits", _fake_add)
    r = client.post(
        f"/api/v1/plan/{body['session_id']}/sites/confirm",
        json={"mandatory": [*body["sites"], "田子坊", "武康路", "M50创意园"]},
        headers=DEVICE_HEADERS,
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert calls == [["田子坊", "武康路", "M50创意园"]]
    # 点名要的外滩保住，普通已排的豫园让位
    assert "已排景点让位——豫园" in out["reply"]
    names = _visit_names(out["plan"])
    assert "外滩" in names and "豫园" not in names


def test_absorbed_wish_moves_from_named_row_to_wish_row(monkeypatch):
    """2026-12-04 二令「对话框和点名卡手填 > 心愿单」：心愿行开局被
    _absorb_wishlist 并进 must_visits，卡面不能把它当对话框点名排顶排，
    要挪到 ❤️ 心愿单行。"""
    from app.api.plan import _site_groups_payload

    client, body, _agent = _open_round(monkeypatch)
    s = _session_of(client, body["session_id"])
    s.absorbed_wish_names = ["外滩"]
    s.must_visits = list(dict.fromkeys([*s.must_visits, "外滩"]))
    groups = {g["city"]: g for g in _site_groups_payload(s)}
    assert "外滩" not in groups["上海"]["wants"]
    assert "外滩" in groups["上海"]["wishes"]
    assert "外滩" not in groups["上海"]["sites"]


def test_absorbed_wish_is_below_dialog_and_handfill_above_scheduled(monkeypatch):
    """扣减档位：对话框点名 + 卡手填 > 心愿单（含吸收） > 已排 > 备选。
    上海 cap 4：手填 2 + 对话点名 1 + 吸收心愿 1 + 普通已排 1 → 普通已排
    让位，心愿保住；再把手填加到 3 个，心愿也没位子，回执要单列「心愿单
    没排上」，不混进「已排景点让位」。"""
    client, body, agent = _open_round(monkeypatch)
    store = client.app.dependency_overrides[get_plan_sessions]()
    s = store.get(body["session_id"], device_id=DEVICE_HEADERS["X-Device-ID"])
    s.absorbed_wish_names = ["豫园"]
    s.must_visits = ["外滩", "豫园"]  # 外滩=对话框点名，豫园=心愿吸收
    s.pending_sites = list(dict.fromkeys([*s.pending_sites, "南京路步行街"]))
    s.site_cities["南京路步行街"] = "上海"
    s.site_kinds.setdefault("南京路步行街", "sight")
    store.save(s)

    calls: list = []

    async def _fake_add(session, names, **kw):
        calls.append(list(names))
        session.state = "ready"
        return session, None, ""

    monkeypatch.setattr(agent, "_add_must_visits", _fake_add)
    extras = ["M50创意园", "武康路"]
    r = client.post(
        f"/api/v1/plan/{body['session_id']}/sites/confirm",
        json={"mandatory": [*s.pending_sites, *extras], "extra": {"上海": extras}},
        headers=DEVICE_HEADERS,
    )
    assert r.status_code == 200, r.text
    out = r.json()
    names = _visit_names(out["plan"])
    assert "豫园" in names and "南京路步行街" not in names
    assert "已排景点让位——南京路步行街" in out["reply"]
    assert "心愿单没排上" not in out["reply"]

    # 第二局：手填 3 个 + 对话点名 1 = 4 满额，吸收心愿与普通已排都得让位
    client2, body2, agent2 = _open_round(monkeypatch)
    store2 = client2.app.dependency_overrides[get_plan_sessions]()
    s2 = store2.get(body2["session_id"], device_id=DEVICE_HEADERS["X-Device-ID"])
    s2.absorbed_wish_names = ["豫园"]
    s2.must_visits = ["外滩", "豫园"]
    store2.save(s2)
    monkeypatch.setattr(agent2, "_add_must_visits", _fake_add)
    extras2 = ["M50创意园", "武康路", "思南公馆"]
    r2 = client2.post(
        f"/api/v1/plan/{body2['session_id']}/sites/confirm",
        json={"mandatory": [*s2.pending_sites, *extras2], "extra": {"上海": extras2}},
        headers=DEVICE_HEADERS,
    )
    assert r2.status_code == 200, r2.text
    out2 = r2.json()
    assert "豫园" not in _visit_names(out2["plan"])
    assert "心愿单没排上——豫园" in out2["reply"]
    assert "已排景点让位" not in out2["reply"]


def test_over_capacity_backups_are_deducted_before_scheduled(monkeypatch):
    """备选优先级最低：上海 已排 2 + 手填 2 + 勾选备选 2 → 容量 4，手填与
    已排全保，勾选的备选整批扣掉并在回复里点名。"""
    client, body, agent = _open_round(monkeypatch)
    alts = body["site_groups"][0]["alts"][:2]
    assert len(alts) == 2, body["site_groups"][0]
    calls: list = []

    async def _fake_add(session, names, **kw):
        calls.append(list(names))
        session.state = "ready"
        return session, None, ""

    monkeypatch.setattr(agent, "_add_must_visits", _fake_add)
    extras = ["M50创意园", "武康路"]
    r = client.post(
        f"/api/v1/plan/{body['session_id']}/sites/confirm",
        json={
            "mandatory": [*body["sites"], *alts, *extras],
            "extra": {"上海": extras},
        },
        headers=DEVICE_HEADERS,
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert calls == [extras]
    assert "这次多勾的 2 个先移出——" + "、".join(alts) in out["reply"]
    assert "让位" not in out["reply"]
    names = _visit_names(out["plan"])
    assert "外滩" in names and "豫园" in names
    assert "加上 " + alts[0] in out["reply"]


def test_capacity_counts_only_city_days():
    """容量=城基准天数×4：2 天同城 8 个，拆城各 4 个。"""
    agent = PlanningAgent(StubAdapter([]))

    def _plan(cities_per_day):
        return ItineraryPlan(
            itinerary_id="it-cap",
            cities=sorted(set(cities_per_day)),
            days=[
                DayPlan(day=i + 1, base_city=c, items=[])
                for i, c in enumerate(cities_per_day)
            ],
        )

    s = PlanSession(session_id="s", device_id="d", cities=["上海"], days=2)
    s.plan = _plan(["上海", "上海"])
    assert agent._site_capacity_by_city(s) == {"上海": 8}
    s.plan = _plan(["上海", "北京"])
    assert agent._site_capacity_by_city(s) == {"上海": 4, "北京": 4}


# --- 站点卡 status 闸（2026-12-05 用户令「we should hv status gate」）--------


class _StatusStore:
    def __init__(self, nonactive=None, active=()):
        self.nonactive = nonactive or {}
        self.active = set(active)

    def nonactive_names(self, city):
        return set(self.nonactive.get(city, ()))

    def candidate_by_name(self, city, name):
        return {"name": name} if (city, name) in self.active else None


def _gate_session(pending, *, cities=("北京",), site_cities=None):
    return types.SimpleNamespace(
        pending_sites=list(pending),
        site_cities=dict(site_cities or {}),
        cities=list(cities),
        pending_site_wishes={},
        pending_site_alts={},
        must_visits=[],
        created_sites=[],
        absorbed_wish_names=[],
        plan=None,
    )


def test_site_status_gate_drops_inactive_keeps_active_and_custom(monkeypatch):
    store = _StatusStore(
        nonactive={"北京": ["北京世园公园", "《12·12》西安事变实景影画"]},
        active=(),
    )
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", lambda: store)
    s = _gate_session(
        ["北京世园公园", "天坛公园", "我的自建点"],
        site_cities={
            "北京世园公园": "北京",
            "天坛公园": "北京",
            "我的自建点": "北京",
        },
    )
    assert _site_status_gate(s, s.pending_sites) == ["天坛公园", "我的自建点"]


def test_site_status_gate_alias_and_active_sibling(monkeypatch):
    """别名按精确归一判下线； inactive 的长名不能靠包含关系吞掉 active 短名。"""
    store = _StatusStore(
        nonactive={
            "西安": ["12·12西安事变"],  # 库内别名的归一形
            "上海": ["北外滩国客中心沙滩嘉年华"],
        },
        active={("北京", "王府井"), ("上海", "北外滩国客中心")},
    )
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", lambda: store)
    s = _gate_session(
        ["12.12西安事变", "北外滩国客中心", "王府井"],
        cities=("西安", "上海", "北京"),
        site_cities={
            "12.12西安事变": "西安",
            "北外滩国客中心": "上海",
            "王府井": "北京",
        },
    )
    assert _site_status_gate(s, s.pending_sites) == ["北外滩国客中心", "王府井"]


def test_site_status_gate_active_row_wins_over_retired_twin(monkeypatch):
    """同城同名一退一活时保留（多源行复活不误杀）。"""
    store = _StatusStore(
        nonactive={"北京": ["北京世园公园"]},
        active={("北京", "北京世园公园")},
    )
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", lambda: store)
    s = _gate_session(["北京世园公园"], site_cities={"北京世园公园": "北京"})
    assert _site_status_gate(s, s.pending_sites) == ["北京世园公园"]


def test_site_status_gate_drops_province_city_tombstone(monkeypatch):
    """下线行的 city 是省级（陕西），请求城是西安——``nonactive_names(西安)``
    新口径（全库下线 − 本城 active 孪生）已覆盖它，卡闸据此剔除
    大明宫遗址博物馆（2026-12-07 用户实报）。"""
    store = _StatusStore(nonactive={"西安": ["大明宫遗址博物馆"]})
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", lambda: store)
    s = _gate_session(
        ["大明宫遗址博物馆", "秦始皇兵马俑博物馆"],
        site_cities={
            "大明宫遗址博物馆": "西安",
            "秦始皇兵马俑博物馆": "西安",
        },
    )
    assert _site_status_gate(s, s.pending_sites) == ["秦始皇兵马俑博物馆"]


def test_site_status_gate_multi_city_unmapped_name_kept(monkeypatch):
    store = _StatusStore({"北京": ["世园公园"]})
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", lambda: store)
    s = _gate_session(["世园公园"], cities=("北京", "上海"))
    assert _site_status_gate(s, s.pending_sites) == ["世园公园"]


def test_site_card_surfaces_share_status_gate(monkeypatch):
    """sites / site_cities / 心愿 / 备选 / 分组载荷四面同一道闸。"""
    store = _StatusStore(nonactive={"北京": ["北京世园公园"], "上海": ["上海某下线馆"]})
    monkeypatch.setattr("app.api.plan.get_poi_detail_store", lambda: store)
    s = _gate_session(
        ["北京世园公园", "天坛公园"],
        cities=("北京", "上海"),
        site_cities={
            "北京世园公园": "北京",
            "天坛公园": "北京",
            "上海某下线馆": "上海",
        },
    )
    s.pending_site_wishes = {"北京": ["北京世园公园", "景山公园"]}
    s.pending_site_alts = {"上海": ["上海某下线馆", "外滩"]}
    assert _site_card_names(s) == ["天坛公园", "景山公园", "外滩"]
    groups = _site_groups_payload(s)
    assert [g["city"] for g in groups] == ["北京"]
    assert groups[0]["sites"] == ["天坛公园"]
    assert groups[0]["wishes"] == ["景山公园"]
    assert groups[0]["alts"] == []


def test_name_is_offline_multi_city_unmapped_uses_global_nonactive(monkeypatch):
    """多城会话里没标城的点：不再直接保留——用全库下线名集复查。
    朱家角大清邮局置 inactive 后，无 site_cities 归属也不得进提案卡。"""
    from app.api.plan import _name_is_offline

    class _GlobalStore:
        def __init__(self, nonactive):
            self._nonactive = nonactive

        def nonactive_names(self, city):
            # city 空串=全库；有城市时返回该城子集（这里返回空）
            return self._nonactive if not city else set()

        def candidate_by_name(self, city, name):
            return None

    store = _GlobalStore({"朱家角大清邮局"})
    assert _name_is_offline(store, "", "朱家角大清邮局") is True
    assert _name_is_offline(store, "", "豫园") is False

    # store 出错时不误杀
    class _Boom:
        def nonactive_names(self, city):
            raise RuntimeError("db down")

        def candidate_by_name(self, city, name):
            return None

    assert _name_is_offline(_Boom(), "上海", "朱家角大清邮局") is False


def test_name_is_offline_active_twin_wins():
    """同名 active 孪生（多源行复活）不判下线。"""
    from app.api.plan import _name_is_offline

    class _Twin:
        def nonactive_names(self, city):
            return {"朱家角大清邮局"}

        def candidate_by_name(self, city, name):
            return {"name": name}

    assert _name_is_offline(_Twin(), "上海", "朱家角大清邮局") is False
