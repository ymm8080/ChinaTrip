"""Planning agent tests (design §6.1-§6.4, §6.9): stub LLM/amap/solver.

All offline (test_gate.py style: asyncio.run, no pytest-asyncio). Stubs are
injected through PlanningAgent's constructor; nothing here touches the
network or the real amap/zhipu backends.
"""

import asyncio
import json
import os
from datetime import time

import pytest

from app.services.agent.hotel_stays import (
    is_hotel_checkin,
    is_hotel_morning,
    is_hotel_night,
)
from app.services.agent.plan import (
    MAX_REPAIR_ROUNDS,
    POI_KEYWORD,
    PlanningAgent,
    PlanSession,
    _category_search_keyword,
    _dedupe_visit_keepers,
    _meal_city_at,
    _plan_lunch_slot,
    _requested_day_count,
    _site_dup,
    clarify_questions,
    current_violations,
)
from app.services.flights import FlightService
from app.services.itinerary import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    RuleSeverity,
    TransferItem,
    VisitItem,
)
from app.services.llm.base import ChatResult
from app.services.llm.zhipu import LLMError, LLMQuotaError
from app.services.poi_details import PoiDetailStore
from app.services.restaurants import is_dinner_placeholder, is_lunch_placeholder
from app.services.trip_items import TripItemService


class ScriptedLLM:
    """Returns canned replies in order; counts chat() calls."""

    name = "scripted"

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls = 0

    async def chat(
        self, messages, *, temperature: float = 0.3, max_tokens=None
    ) -> ChatResult:
        self.calls += 1
        assert self.replies, "scripted replies exhausted"
        return ChatResult(content=self.replies.pop(0), model="scripted")


class _EmptyFlights(FlightService):
    """任何城市对都无航班 → 去程/回程退回火车或占位。"""

    async def search(self, from_city, to_city, date):
        return []


class ExplodingLLM:
    """Any call is a bug sentinel (clarify path must not burn the LLM)."""

    name = "explode"

    async def chat(
        self, messages, *, temperature: float = 0.3, max_tokens=None
    ) -> ChatResult:
        raise LLMError("backend down")


class FlakyLLM:
    """First ``failures`` calls raise (backend stall), then one canned reply."""

    name = "flaky"

    def __init__(self, failures: int, then: str) -> None:
        self.failures = failures
        self.then = then
        self.calls = 0

    async def chat(
        self, messages, *, temperature: float = 0.3, max_tokens=None
    ) -> ChatResult:
        self.calls += 1
        if self.calls <= self.failures:
            raise LLMError("zhipu request timeout: ReadTimeout")
        return ChatResult(content=self.then, model="flaky")


class QuotaDeadLLM:
    """Every call raises the provider quota-exhausted error (code 1310)."""

    name = "quota-dead"

    def __init__(self, recover_at: str | None = "2026-11-15 01:24:32") -> None:
        self.recover_at = recover_at
        self.calls = 0

    async def chat(
        self, messages, *, temperature: float = 0.3, max_tokens=None
    ) -> ChatResult:
        self.calls += 1
        raise LLMQuotaError(
            f"zhipu http status 429 (quota exhausted until {self.recover_at}): ...",
            recover_at=self.recover_at,
        )


class StubAmap:
    def __init__(self, pois=None, exc: Exception | None = None) -> None:
        self.pois = pois or []
        self.exc = exc
        self.calls: list[tuple[str, str | None]] = []

    async def search_poi(self, keywords, *, city=None, page=1):
        self.calls.append((keywords, city))
        if self.exc is not None:
            raise self.exc
        # 2026-11-01 同城优先（用户拍板「不应该有跨城用点」）：诚实图商
        # citylimit 语义——带 city 检索只回该城点位，异地行一概不返回；
        # 无 city 的全国检索维持原样。引擎层对异地命中的拒收由
        # test_plan_candidates_require_location（北京钟楼案）守护。
        if city:
            want = city.removesuffix("市")
            return [
                p
                for p in self.pois
                if str(p.get("city") or "").removesuffix("市") == want
            ]
        return self.pois


class DistanceAmap(StubAmap):
    """StubAmap + amap-style leg measurement (v2.4.3 enrich path)."""

    def __init__(self, pois=None, meters=1100, seconds=900, exc=None):
        super().__init__(pois, exc=exc)
        self.meters = meters
        self.seconds = seconds
        self.route_calls = []
        self.hours_calls = []
        self.search_calls = []

    async def walking_route(
        self, origin, destination, *, origin_id=None, destination_id=None
    ):
        self.route_calls.append((origin, destination, origin_id, destination_id))
        if self.exc is not None:
            raise self.exc
        return {
            "distance_m": self.meters,
            "duration_s": self.seconds,
            "steps": [],
            "polyline": [],
        }

    async def place_hours(self, poi_id):
        self.hours_calls.append(poi_id)
        if self.exc is not None:
            raise self.exc
        return {"opening_hours": "09:00-17:00", "rating": "4.8"}

    async def search_hours(self, keyword, city=None):
        self.search_calls.append((keyword, city))
        if self.exc is not None:
            raise self.exc
        return {
            "opening_hours": "09:00-21:00",
            "rating": None,
            "matched": keyword,
            "poi_id": "B00TEST01",
        }


_PENDING_SAVE: dict = {}
# 会话登记：_wish_row 只拿到 (svc, iid)，靠它找到对应会话做保存物化
_SESSIONS: list = []


def _save(agent, session):
    """2026-11-15 用户拍板「心愿单只在保存新行程/保存修改/删除时进数据库」：
    规划回合只写会话态，行在保存时物化——断言行的用例先走一次保存。"""
    _SESSIONS.append((agent, session))
    agent.commit_wish_drafts(session)
    return session


def _flush(svc, iid):
    """改走 _wish_row 的用例：这里补一次保存物化（规划期不写库，行在保存时
    才物化——2026-11-15 用户拍板）。"""
    candidates = list(_LAST_SESSION) + [s for _a, s in _SESSIONS]
    for session in candidates:
        if session.plan is None or session.plan.itinerary_id != iid:
            continue
        agent = next(
            (a for a, s in _SESSIONS if a._trip_items is svc),
            None,
        )
        if agent is None:
            continue
        agent.commit_wish_drafts(session)


_LAST_SESSION: list = []


def run(coro):
    out = asyncio.run(coro)
    # message()/confirm_sites() 深拷贝会话：记住返回的活对象，供 _flush 做
    # 保存物化（2026-11-15：行只在保存时落库）。
    if isinstance(out, tuple) and out and hasattr(out[0], "wish_sources"):
        _LAST_SESSION[:] = [out[0]]
    return out


@pytest.fixture(autouse=True)
def _llm_select_mode():
    """本文件守护 LLM 选点（备用模式）语义；算法主路径见 test_algo_v0.py。"""
    os.environ["PLAN_SELECT_MODE"] = "llm"
    yield
    os.environ.pop("PLAN_SELECT_MODE", None)


def v0_reply(items, assumptions=None) -> str:
    return json.dumps(
        {"items": items, "assumptions": assumptions or []}, ensure_ascii=False
    )


def edit_reply(reply: str, diffs, need=None, wishes=None) -> str:
    payload = {"reply": reply, "diffs": diffs, "need_clarification": need or []}
    if wishes is not None:
        payload["wishes"] = wishes
    return json.dumps(payload, ensure_ascii=False)


def repair_reply(diffs) -> str:
    return json.dumps({"diffs": diffs}, ensure_ascii=False)


SH_HZ_ITEMS = [
    {
        "name": "外滩",
        "city": "上海",
        "category": "sight",
        "day": 1,
        "duration_minutes": 90,
    },
    {
        "name": "豫园",
        "city": "上海",
        "category": "sight",
        "day": 1,
        "duration_minutes": 60,
    },
    {
        "name": "西湖",
        "city": "杭州",
        "category": "sight",
        "day": 2,
        "duration_minutes": 120,
    },
]

SH_CD_ITEMS = [
    {
        "name": "外滩",
        "city": "上海",
        "category": "sight",
        "day": 1,
        "duration_minutes": 90,
    },
    {
        "name": "豫园",
        "city": "上海",
        "category": "sight",
        "day": 1,
        "duration_minutes": 60,
    },
    {
        "name": "宽窄巷子",
        "city": "成都",
        "category": "sight",
        "day": 2,
        "duration_minutes": 120,
    },
]

AMAP_POIS = [
    {
        "name": "外滩",
        "city": "上海",
        "category": "风景名胜",
        "source_poi_id": "B000A7BD6C",
        "location": {"lon": 121.49, "lat": 31.24},
        "address": "中山东一路",
        "opening_hours": "全年 全天开放",
    },
    {
        "name": "豫园",
        "city": "上海",
        "category": "风景名胜",
        "source_poi_id": "B000A7U3C8",
        "location": {"lon": 121.49, "lat": 31.23},
        "address": "文昌路",
        "opening_hours": "09:00-17:00",
    },
    {
        "name": "东方明珠",
        "city": "上海",
        "category": "风景名胜",
        "source_poi_id": "B000A8UIN8",
        "location": {"lon": 121.50, "lat": 31.24},
    },
]


def all_visits(session):
    return [i for d in session.plan.days for i in d.items if isinstance(i, VisitItem)]


def non_hotel_visits(session):
    """观光/候选条目（剔除酒店骨架卡：入住/夜卡/次日晨卡——2026-11-13）。"""
    return [
        v
        for v in all_visits(session)
        if not (is_hotel_checkin(v) or is_hotel_night(v) or is_hotel_morning(v))
    ]


def all_transfers(session):
    return [
        i for d in session.plan.days for i in d.items if isinstance(i, TransferItem)
    ]


def hard_errors(session):
    return [v for v in current_violations(session) if v.severity == RuleSeverity.error]


# --- clarify flow (§6.1: <=2 questions, no LLM burned) ---------------------


def test_start_incomplete_request_clarifies_without_llm():
    agent = PlanningAgent(ExplodingLLM())  # any LLM call would raise
    session = run(agent.start(device_id="d1", cities=[], days=0))
    assert session.state == "clarify"
    assert session.clarify_count == 1
    assert session.plan is None
    questions = clarify_questions(session)
    assert any("天" in q for q in questions)
    assert any("城市" in q for q in questions)


def test_clarify_asks_origin_and_destination_first():
    agent = PlanningAgent(ExplodingLLM())
    session = run(agent.start(device_id="d1", cities=[], days=0))
    questions = clarify_questions(session)
    # 城市问题排第一，且明确问出发地/目的地（用户令 1018）
    assert "出发" in questions[0] and "目的地" in questions[0]


def test_clarify_answer_completes_then_generates_v0():
    agent = PlanningAgent(ScriptedLLM([v0_reply(SH_HZ_ITEMS)]))
    session = run(agent.start(device_id="d1", cities=[], days=0))
    assert session.state == "clarify"
    session, reply, change = run(agent.message(session, "想去上海和杭州，玩 2 天"))
    assert session.state == "ready"
    assert session.cities == ["上海", "杭州"]
    assert session.days == 2
    assert session.plan is not None and session.plan.days
    assert change is None
    assert "初版行程" in reply


def test_clarify_exhausted_no_city_asks_destination_no_default():
    # 2026-11-12 类级修订（撤 DEFAULT_CITY「北京」硬编码兜底）：天数有中性
    # 默认，目的地没有——编造一座城对非该城用户必是错行程。澄清耗尽仍
    # 无城市 → 再问目的地，不生成假行程、不烧 LLM。
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm)
    session = run(agent.start(device_id="d1", cities=[], days=0))
    session, reply1, _ = run(agent.message(session, "还没想好"))
    assert session.state == "clarify"
    assert session.clarify_count == 2
    session, reply2, _ = run(agent.message(session, "你看着办"))
    assert session.state == "clarify"
    assert session.plan is None
    assert llm.calls == 0
    assert "目的地" in reply2 and "城市" in reply2


def test_clarify_exhausted_with_city_forces_v0_on_default_days():
    # §6.1 耗尽兜底保留面：历史消息解析得出城市时照常生成（天数默认 6）。
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm)
    session = run(agent.start(device_id="d1", cities=[], days=0))
    session, reply1, _ = run(agent.message(session, "想去上海和杭州"))
    assert session.state == "clarify"  # 城市齐、天数缺 → 追问
    session, reply2, _ = run(agent.message(session, "你看着办"))
    assert session.state == "ready"
    assert session.cities == ["上海", "杭州"]
    assert session.days == 6
    assert llm.calls == 1  # only the forced v0 generation
    assert any("默认" in a for a in session.assumptions)
    assert reply2


# --- sightseeing preference round (one ask before v0) -----------------------
#
# 2026-11-08 屏蔽期：偏好轮默认下线（plan._PREF_ROUND_ENABLED=False），
# 待补充信息后解封。本文件大量用例以偏好轮为状态脚手架（start → clarify
# → ready），由根 conftest 的 autouse fixture 全局临时开闸按历史口径跑；
# 屏蔽期默认行为由 test_pref_round_blocked_by_default 在用例内单独翻回
# 默认验收。解封后该 fixture 与开关用例都是无害冗余，可一并撤掉。


def test_pref_round_blocked_by_default_goes_straight_to_v0(monkeypatch):
    """屏蔽期默认行为：完整请求不再追问「偏好哪类玩法」，直接出 v0。"""
    import app.services.agent.plan as _plan_mod

    monkeypatch.setattr(_plan_mod, "_PREF_ROUND_ENABLED", False)
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm)
    session = run(agent.start(device_id="d1", cities=["上海", "杭州"], days=2))
    assert session.state == "ready"
    assert session.pref_asked is False
    assert session.plan is not None and session.plan.days
    assistant_texts = [m.content for m in session.history if m.role == "assistant"]
    assert not any("偏好哪类玩法" in t or "无特别要求" in t for t in assistant_texts)
    assert llm.calls == 1  # straight to v0, no preference detour


def test_start_complete_without_preferences_asks_preference():
    agent = PlanningAgent(ExplodingLLM())  # the round must not burn the LLM
    session = run(agent.start(device_id="d1", cities=["上海"], days=3))
    assert session.state == "clarify"
    assert session.clarify_count == 1
    assert session.pref_asked is True
    questions = clarify_questions(session)
    assert any(("偏好" in q or "观光" in q) and "无特别要求" in q for q in questions)
    assert any("博物馆人文" in q and "慢慢逛" in q for q in questions)


def test_preference_answer_is_stored_and_generates_v0():
    agent = PlanningAgent(ScriptedLLM([v0_reply(SH_HZ_ITEMS)]))
    session = run(agent.start(device_id="d1", cities=["上海", "杭州"], days=2))
    assert session.state == "clarify"
    session, reply, change = run(agent.message(session, "喜欢博物馆和美食"))
    assert session.state == "ready"
    assert session.preferences == "喜欢博物馆和美食"
    assert session.pref_asked is False
    assert session.plan is not None and session.plan.days
    assert "初版行程" in reply
    assert change is None


def test_preference_skip_word_keeps_preferences_empty_and_generates_v0():
    agent = PlanningAgent(ScriptedLLM([v0_reply(SH_HZ_ITEMS)]))
    session = run(agent.start(device_id="d1", cities=["上海"], days=2))
    session, reply, _ = run(agent.message(session, "无特别要求"))
    assert session.state == "ready"
    assert session.preferences == ""
    assert session.pref_asked is False
    assert session.plan is not None and session.plan.days
    assert session.assumptions
    assert "初版行程" in reply


def test_preference_reply_is_wish_and_gets_scheduled():
    """2026-10-31 用户实测回归（「所有的回复都是心愿」拍板）：偏好问答
    回「看熊猫」曾只被存成偏好字符串，行程里没有任何熊猫条目。回复必须
    落心愿单并经语义绑定排期成真实 POI（熊猫基地本体，必去钉选）。

    排期断言按环境分层：行程里真有熊猫件（有库环境的 LLM 选点）时行
    必须已排期；CI 无 PostgreSQL 时 LLM 选点池为空、熊猫件不进行程，
    行留心愿单是既有降级——契约锚在「行落库 + 绑定 poi_id」。"""
    svc = TripItemService()
    store = PoiDetailStore()  # memory mode
    store.upsert(
        "B-PANDA-BASE",
        city="成都",
        name="成都大熊猫繁育研究基地",
        location=(104.1441, 30.7327),
        # 2026-11-04 数据完整度闸：地址/评分/开放时间三空的行不进自动
        # 排期池（白鹿原骨架行事故）——夹具补评分，否则整城无候选退成
        # 占位卡，测不到「看熊猫→熊猫基地」这条心愿绑定链
        rating=4.7,
    )
    amap = DistanceAmap([])  # 图商全空：熊猫只能来自库内核心词绑定
    llm = ScriptedLLM(
        [
            v0_reply(
                [
                    {
                        "name": "成都大熊猫繁育研究基地",
                        "city": "成都",
                        "category": "sight",
                        "day": 2,
                        "duration_minutes": 150,
                    }
                ]
            )
        ]
    )
    agent = PlanningAgent(
        llm,
        amap_client=amap,
        poi_details=store,
        trip_items=svc,
        auto_restaurants=False,
    )
    session = run(agent.start(device_id="d1", cities=["成都"], days=2))
    assert session.state == "clarify"
    assert session.pref_asked is True
    session, reply, _ = run(agent.message(session, "看熊猫"))
    assert session.state == "ready"
    assert session.preferences == "看熊猫"
    assert llm.calls == 1  # 绑定走库内核心词，心愿管线不烧 LLM
    # 语义绑定落到真身（有 poi_id/坐标），不是按名称占位卡——这是本用例
    # 的主契约。v0 计划里排不排得上由候选池/多城窗口决定（库内同名多行
    # 时选点可能排到别的熊猫点位），所以榜身断言打在绑定结果上。
    bound = (session.wish_bindings or {}).get("看熊猫") or agent._wish_bindings.get(
        "看熊猫"
    )
    assert bound is not None, "偏好回复必须做语义绑定"
    assert bound.get("name") == "成都大熊猫繁育研究基地"
    assert bound.get("source_poi_id") == "B-PANDA-BASE"
    # 心愿行逐字建行；排期时收口为已排期
    iid = session.plan.itinerary_id
    _save(agent, session)
    groups = svc.list_groups(iid)
    row = next(
        (i for rows in groups.values() for i in rows if i["name"] == "看熊猫"),
        None,
    )
    assert row is not None, "偏好回复必须落心愿单行"
    assert row.get("poi_id") == "B-PANDA-BASE"
    panda_on_plan = any(
        "熊猫" in item.name for day in session.plan.days for item in day.items
    )
    if panda_on_plan:
        assert row["status"] == "scheduled"
    assert any("熊猫基地" in a or "看熊猫" in a for a in session.assumptions)


def test_preference_style_reply_without_grounding_stays_preference():
    """「慢慢逛」这类落不到真实 POI 的风格回复维持纯偏好语义——不建
    心愿行，不被吸收链变成占位卡（2026-10-31 拍板的落空闸）。"""
    svc = TripItemService()
    store = PoiDetailStore()  # memory mode：空库
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(
        llm,
        amap_client=DistanceAmap(AMAP_POIS),
        poi_details=store,
        trip_items=svc,
        auto_restaurants=False,
    )
    session = run(agent.start(device_id="d1", cities=["上海", "杭州"], days=2))
    session, _, _ = run(agent.message(session, "慢慢逛"))
    assert session.state == "ready"
    assert session.preferences == "慢慢逛"
    _save(agent, session)
    groups = svc.list_groups(session.plan.itinerary_id)
    assert not any(i["name"] == "慢慢逛" for rows in groups.values() for i in rows)


def test_start_with_preferences_generates_v0_without_preference_round():
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm)
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=2, preferences="亲子")
    )
    assert session.state == "ready"
    assert session.pref_asked is False
    assert session.clarify_count == 0
    assistant_texts = [m.content for m in session.history if m.role == "assistant"]
    assert not any("无特别要求" in t for t in assistant_texts)
    assert llm.calls == 1  # straight to v0, no preference detour


# --- v0 generation ---------------------------------------------------------


def test_v0_amap_transfer_and_solved_schedule():
    items = [
        # 出发城市的景点按产品规则 2026-10-19 被丢弃并写假设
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
            "day": 1,
            # 75' 轻点（2026-11-04 大点闸 >80min 最晚 15:30 开场）：day1
            # 13:14 抵 +150 地板=15:44 起排，90' 大点装不下→会被丢弃。
            "duration_minutes": 75,
        },
        {
            "name": "拙政园",
            "city": "苏州",
            "category": "sight",
            "day": 2,
            "duration_minutes": 90,
        },
        # 返程占位 17:00，最后一天仍装得下活动
        {
            "name": "留园",
            "city": "苏州",
            "category": "sight",
            "day": 3,
            "duration_minutes": 60,
        },
    ]
    # 2026-11-01 同城优先（用户拍板「不应该有跨城用点」）：stub=诚实
    # 图商 citylimit——杭州/苏州检索只回本城真点位，上海景点绝不出现在
    # 他城返回里。
    hz_sz_pois = [
        {
            "name": "西湖",
            "city": "杭州",
            "category": "风景名胜",
            "source_poi_id": "B000XIHU01",
            "location": {"lon": 120.15, "lat": 30.25},
            "address": "龙井路1号",
            "opening_hours": "全年 全天开放",
        },
        {
            "name": "拙政园",
            "city": "苏州",
            "category": "风景名胜",
            "source_poi_id": "B000ZHUO01",
            "location": {"lon": 120.62, "lat": 31.33},
            "address": "东北街178号",
            "opening_hours": "07:30-17:30",
        },
        {
            "name": "留园",
            "city": "苏州",
            "category": "风景名胜",
            "source_poi_id": "B000LIU001",
            "location": {"lon": 120.60, "lat": 31.32},
            "address": "留园路338号",
            "opening_hours": "07:30-17:00",
        },
    ]
    llm = ScriptedLLM([v0_reply(items)])
    amap = StubAmap(hz_sz_pois)
    agent = PlanningAgent(llm, amap_client=amap, auto_restaurants=False)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海", "杭州", "苏州"],
            days=3,
            preferences="博物馆",
        )
    )
    assert session.state == "ready"
    plan = session.plan
    assert len(plan.days) == 3
    # 酒店入住卡（2026-11-01 落地首停）不算观光点：形状断言剔除、
    # 单独断言两张（杭州 day1 / 苏州 day2 落地各一张）；每晚酒店卡
    # （2026-11-07）同口径剔除
    visits = [
        v
        for v in all_visits(session)
        if not (is_hotel_checkin(v) or is_hotel_night(v) or is_hotel_morning(v))
        and getattr(v, "category", "") != "food"  # 2026-11-13 六拍：转场日也补餐卡
        # 2026-11-13 六拍：空到达日补的「城市漫步（自由安排）」占位不算观光点
        and not str(getattr(v, "item_id", "")).startswith("citywalk-ph-")
    ]
    # 第二段杭州→苏州是汽车（mode=car）：落地首停规则只认火车/飞机
    assert sum(1 for v in all_visits(session) if is_hotel_checkin(v)) == 1
    transfers = all_transfers(session)
    assert len(visits) == 3  # 外滩位于出发城市，未列入行程
    assert "外滩" not in {v.name for v in visits}
    assert any(
        "出发城市 上海" in a and "出发日只安排交通" in a for a in session.assumptions
    )
    # 交通段 = 城际腿（结束城市=苏州即行程终点，2026-11-13 起不自动回家）
    assert len(transfers) == 2
    dep, hop = transfers
    assert (dep.from_city, dep.to_city, dep.day) == ("上海", "杭州", 1)
    # 去程优先飞机（2026-11-04 拍板）：航班源有 09:00 档就选它，火车让位
    assert dep.mode == "flight"
    assert dep.flight_no == "MU1001"
    assert dep.start_time == time(9, 0)
    assert (hop.from_city, hop.to_city, hop.day) == ("杭州", "苏州", 2)
    # 出发城市不再抓 POI 候选（产品规则 2026-10-19）
    # v0 候选拉取按城市序；条目缺坐标回填的专名查询（backfill）不计入
    assert [city for k, city in amap.calls if k == POI_KEYWORD] == ["杭州", "苏州"]
    # solver placed every visit (§6.9 pipeline backend)
    assert all(v.start_time is not None for v in visits)
    # 最后一天是完整活动日（结束城市即终点，不再有返程腿占晚窗）
    assert any(v.name == "留园" and v.day == 3 for v in visits)
    # amap enrichment: matched candidate name carries the source poi_id
    by_name = {v.name: v for v in visits}
    assert by_name["西湖"].poi_id == "B000XIHU01"
    # every recommendation carries its concrete address + opening hours
    assert by_name["西湖"].address == "龙井路1号"
    assert by_name["西湖"].opening_hours == "全年 全天开放"
    assert "假设中等节奏、不早起" in session.assumptions


def _two_stop_items():
    return [
        {
            "name": "豫园",
            "city": "上海",
            "category": "sight",
            "day": 2,
            "duration_minutes": 60,
        },
        {
            "name": "外滩",
            "city": "上海",
            "category": "sight",
            "day": 2,
            "duration_minutes": 90,
        },
    ]


def _day2_visits(session):
    by_day = {}
    for v in all_visits(session):
        # 酒店骨架卡（入住/夜卡/次日晨卡）不是观光点（2026-11-13）
        if is_hotel_checkin(v) or is_hotel_night(v) or is_hotel_morning(v):
            continue
        by_day.setdefault(v.day, []).append(v)
    return by_day.get(2, [])


def test_v0_adjacent_stops_enriched_by_amap_distance():
    """v2.4.3: measured walking legs replace the straight-line estimate."""
    llm = ScriptedLLM([v0_reply(_two_stop_items())])
    amap = DistanceAmap(AMAP_POIS)
    agent = PlanningAgent(llm, amap_client=amap, auto_restaurants=False)
    session = run(
        agent.start(
            device_id="d1",
            cities=["杭州", "上海"],
            days=2,
            preferences="博物馆",
        )
    )
    assert session.state == "ready"
    day2 = _day2_visits(session)
    assert {v.name for v in day2} == {"豫园", "外滩"}
    first = day2[0]
    # measured, not estimated: leg_source flips and the stub's numbers win
    assert first.leg_source == "amap"
    assert first.distance_to_next_km == pytest.approx(1.1, abs=0.01)
    assert first.next_walk_minutes == 15
    assert amap.route_calls, "legs must be measured via walking_route"
    assert amap.route_calls[0][2] and amap.route_calls[0][3], (
        "POI ids should ride along for route snapping"
    )


class CtripStub:
    """ctrip_hours reader stub (agent-injected, no network)."""

    def __init__(self):
        self.calls = []

    async def hours_for(self, city, name):
        self.calls.append((city, name))
        return "全年全天开放"


class NullCtrip:
    async def hours_for(self, city, name):
        return None


def test_v0_store_hit_fills_without_live_calls():
    """v2.4.4: a store hit fills the card with zero live calls."""
    store = PoiDetailStore()  # memory mode
    store.upsert(
        "B000A7U3C8",
        city="上海",
        name="豫园",
        address="文昌路",
        opening_hours="09:00-17:00",
        hours_source="amap_v5_detail",
    )
    amap = DistanceAmap(AMAP_POIS)
    ctrip = CtripStub()
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(_two_stop_items())]),
        amap_client=amap,
        poi_details=store,
        ctrip_hours=ctrip,
        auto_restaurants=False,
    )
    session = run(
        agent.start(
            device_id="d1",
            cities=["杭州", "上海"],
            days=2,
            preferences="博物馆",
        )
    )
    assert session.state == "ready"
    visits = {v.name: v for v in all_visits(session)}
    assert visits["豫园"].opening_hours == "09:00-17:00"
    assert visits["豫园"].address == "文昌路"
    # 库命中（豫园）→ 不触网；均衡回填的新卡无库行，enrich 走 ctrip
    # 取小时属预期（2026-10-31 跨天均衡新语义），只断言库内条目不触网。
    assert ("上海", "豫园") not in ctrip.calls
    assert "B000A7U3C8" not in set(amap.hours_calls)


def test_v0_store_miss_runs_ctrip_first_then_appends():
    """v2.4.4 修订: 库未命中当场走链，携程先命中即 APPEND 入库。"""
    pois = [
        {
            "name": "豫园",
            "city": "上海",
            "category": "风景名胜",
            "source_poi_id": "B000A7U3C8",
            "location": {"lon": 121.49, "lat": 31.23},
            "address": "文昌路",
            "opening_hours": None,
        },
        {
            "name": "外滩",
            "city": "上海",
            "category": "风景名胜",
            "source_poi_id": "B000A7BD6C",
            "location": {"lon": 121.49, "lat": 31.24},
            "address": "中山东一路",
            "opening_hours": None,
        },
    ]
    store = PoiDetailStore()
    amap = DistanceAmap(pois)
    ctrip = CtripStub()
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(_two_stop_items())]),
        amap_client=amap,
        poi_details=store,
        ctrip_hours=ctrip,
    )
    session = run(
        agent.start(
            device_id="d1",
            cities=["杭州", "上海"],
            days=2,
            preferences="博物馆",
        )
    )
    assert session.state == "ready"
    assert ctrip.calls, "携程应先于高德被问询"
    assert amap.hours_calls == [], "携程命中后高德不应再被问询"
    got = store.get("B000A7U3C8")
    assert got["opening_hours"] == "全年全天开放"
    assert got["hours_source"] == "ctrip"


def test_v0_store_miss_no_poi_id_search_appends():
    """v2.4.4 修订: 无 poi_id 条目走 携程(miss)→关键词搜索 并按 amap id 入库。"""
    pois = [
        {
            "name": "豫园",
            "city": "上海",
            "category": "风景名胜",
            "location": {"lon": 121.49, "lat": 31.23},
            "address": "文昌路",
            "opening_hours": None,
        },
        {
            "name": "外滩",
            "city": "上海",
            "category": "风景名胜",
            "location": {"lon": 121.49, "lat": 31.24},
            "address": "中山东一路",
            "opening_hours": None,
        },
    ]
    store = PoiDetailStore()
    amap = DistanceAmap(pois)
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(_two_stop_items())]),
        amap_client=amap,
        poi_details=store,
        ctrip_hours=NullCtrip(),
    )
    session = run(
        agent.start(
            device_id="d1",
            cities=["杭州", "上海"],
            days=2,
            preferences="博物馆",
        )
    )
    assert session.state == "ready"
    assert amap.search_calls, "关键词搜索是高德侧兜底"
    filled = [v for v in all_visits(session) if v.opening_hours == "09:00-21:00"]
    assert filled, "无 poi_id 条目应被关键词搜索回填"
    assert store.get("B00TEST01") is not None, "命中应 APPEND 入库"


def test_v0_poi_details_read_from_store():
    """v2.4.4: planning reads address/hours from the poi detail store."""
    store = PoiDetailStore()  # memory mode (no session factory)
    store.upsert(
        "B000A7U3C8",
        city="上海",
        name="豫园",
        address="文昌路",
        opening_hours="09:00-17:00",
        hours_source="amap_v5_detail",
    )
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(_two_stop_items())]),
        amap_client=StubAmap(AMAP_POIS),
        poi_details=store,
    )
    session = run(
        agent.start(
            device_id="d1",
            cities=["杭州", "上海"],
            # days=3：返程腿落 day3，day2 成无离城闸的中间日——days=2 时
            # day2 既是末天又带返程，上午闸装不下豫园+外滩+偏好追加条目，
            # 外滩无时刻→不入库种子（断言 store 写穿失败）
            days=3,
            preferences="博物馆",
        )
    )
    assert session.state == "ready"
    visits = {v.name: v for v in all_visits(session)}
    assert visits["豫园"].opening_hours == "09:00-17:00"
    assert visits["豫园"].address == "文昌路"
    # 外滩 carries v3 payload hours → written through as a job seed
    assert store.get("B000A7BD6C") is not None


def test_v0_leg_enrich_degrades_to_estimate():
    """No measurement capability -> the straight-line estimate stays."""
    llm = ScriptedLLM([v0_reply(_two_stop_items())])
    agent = PlanningAgent(llm, amap_client=StubAmap(AMAP_POIS), auto_restaurants=False)
    session = run(
        agent.start(
            device_id="d1",
            cities=["杭州", "上海"],
            days=2,
            preferences="博物馆",
        )
    )
    assert session.state == "ready"
    first = _day2_visits(session)[0]
    assert first.leg_source == "estimate"
    assert first.distance_to_next_km == pytest.approx(1.11, abs=0.05)


def test_v0_amap_failure_falls_back_to_placeholder_candidates():
    llm = ScriptedLLM(
        [
            v0_reply(
                [
                    {
                        "name": "北京博物馆",
                        "city": "北京",
                        "category": "sight",
                        "day": 1,
                        "duration_minutes": 60,
                    },
                    {
                        "name": "北京老街",
                        "city": "北京",
                        "category": "sight",
                        "day": 1,
                        "duration_minutes": 60,
                    },
                ]
            )
        ]
    )
    agent = PlanningAgent(
        llm,
        amap_client=StubAmap(exc=RuntimeError("amap down")),
        auto_restaurants=False,  # 断言候选占位条数：午餐占位件不算候选
    )
    session = run(
        agent.start(
            device_id="d1",
            cities=["北京"],
            days=1,
            preferences="博物馆",
        )
    )
    assert session.state == "ready"
    assert any("占位" in a for a in session.assumptions)
    # 2 个占位条目 + 酒店骨架卡：首日「从酒店出发」（2026-11-15 整天行程
    # 首日也要酒店卡）+ 每晚夜卡
    day1 = session.plan.days[0].items
    assert len(day1) == 4
    assert sum(1 for i in day1 if is_hotel_night(i)) == 1
    assert sum(1 for i in day1 if is_hotel_morning(i)) == 1


def test_v0_degraded_store_refuses_placeholder_candidates():
    """2026-10-25 占位事故门禁：库 DB 锁存中（空内存）+ 高德也挂 →
    拒绝占位假点出货（PoiStoreUnavailableError），不再 2/2/1/0 假行程。"""
    import app.services.poi_details as poi_mod
    from app.services.agent.plan import PoiStoreUnavailableError

    class DownFactory:
        def __call__(self):
            raise RuntimeError("connection refused")

    store = poi_mod.PoiDetailStore(session_factory=DownFactory())
    assert store.top_pois_in_city("苏州") == []  # 内部吞掉 DB 错 → 锁存
    assert store.db_degraded()
    agent = PlanningAgent(
        ScriptedLLM([]),
        amap_client=StubAmap(exc=RuntimeError("amap quota down")),
        poi_details=store,
    )
    with pytest.raises(PoiStoreUnavailableError):
        run(agent._collect_candidates(["苏州"]))


def test_v0_candidate_durations_pass_through():
    """库时长直通上料（2026-10-31 拍板拆除 180 钳制闸）——240 就上料 240。"""
    store = PoiDetailStore()
    store.upsert(
        "P1",
        city="重庆",
        name="超长时长景点",
        category="attraction",
        location=(106.5, 29.5),
        rating=4.5,
        suggested_duration_min=240,
    )
    agent = PlanningAgent(ScriptedLLM([]), amap_client=None, poi_details=store)
    candidates, _ = run(agent._collect_candidates(["重庆"]))
    by_name = {c["name"]: c for c in candidates}
    assert by_name["超长时长景点"]["suggested_duration_min"] == 240


class PerCityAmap:
    """Different canned POIs per city (real-ish coordinates)."""

    def __init__(self, pois_by_city: dict[str, list[dict]]) -> None:
        self.pois_by_city = pois_by_city
        self.calls: list[str | None] = []

    async def search_poi(self, keywords, *, city=None, page=1):
        self.calls.append(city)
        return self.pois_by_city.get(city, [])


def _poi(name: str, lon: float, lat: float) -> dict:
    return {"name": name, "location": {"lon": lon, "lat": lat}}


def test_v0_uncovered_pair_without_coords_degrades_to_flight():
    llm = ScriptedLLM(
        [
            v0_reply(
                [
                    {
                        "name": "莫高窟",
                        "city": "敦煌",
                        "category": "sight",
                        "day": 1,
                        "duration_minutes": 120,
                    },
                    {
                        "name": "中山桥",
                        "city": "兰州",
                        "category": "sight",
                        "day": 2,
                        "duration_minutes": 60,
                    },
                ]
            )
        ]
    )
    # 航班源也空 → 去程/回程都无班次，走既有占位口径（不是服务选班）
    agent = PlanningAgent(llm, flight_service=_EmptyFlights())
    session = run(
        agent.start(
            device_id="d1",
            cities=["敦煌", "兰州"],
            days=2,
            preferences="博物馆",
        )
    )
    transfers = all_transfers(session)
    # 敦煌→兰州 is ~1000km: a 90-minute drive is nonsense, placeholder as flight
    assert transfers[0].mode == "flight"
    assert transfers[0].duration_minutes == 180
    assert any("无班次" in a for a in session.assumptions)
    # the fixed 09:00 flight window still lets the solver place everything
    assert all(v.start_time is not None for v in all_visits(session))


def test_v0_far_pair_with_coords_is_flight_placeholder():
    llm = ScriptedLLM(
        [
            v0_reply(
                [
                    {
                        "name": "天涯海角",
                        "city": "三亚",
                        "category": "sight",
                        "day": 1,
                        "duration_minutes": 120,
                    },
                    {
                        "name": "中央大街",
                        "city": "哈尔滨",
                        "category": "sight",
                        "day": 2,
                        "duration_minutes": 90,
                    },
                ]
            )
        ]
    )
    amap = PerCityAmap(
        {
            "三亚": [_poi("天涯海角", 109.22, 18.24)],
            "哈尔滨": [_poi("中央大街", 126.62, 45.76)],
        }
    )
    agent = PlanningAgent(llm, amap_client=amap, auto_restaurants=False)
    session = run(
        agent.start(
            device_id="d1",
            cities=["北京", "三亚", "哈尔滨"],
            days=4,
            preferences="海岛与冰雪",
        )
    )
    transfers = all_transfers(session)
    assert len(transfers) == 2  # 出发段 + 城际段（开放行程无返程段）
    # 三亚→哈尔滨 两端都有坐标锚点（均为目的地，出发城市不抓候选），
    # 直线约 3400 公里 >600km 距离闸（2026-11-06 拍板）：航班源优先选班
    # （mock MU1001），不再落 3 小时占位。
    hop = transfers[1]
    # 4 天 2 目的地均分：三亚 day1-2、哈尔滨 day3-4，城际腿落在哈尔滨首日
    assert (hop.from_city, hop.to_city, hop.day) == ("三亚", "哈尔滨", 3)
    assert hop.mode == "flight"
    assert hop.flight_no == "MU1001"
    assert hop.duration_minutes == 180
    assert [c for c in amap.calls] == ["三亚", "哈尔滨"]  # origin 无 amap 调用


def test_v0_near_pair_with_coords_is_car_placeholder():
    llm = ScriptedLLM(
        [
            v0_reply(
                [
                    {
                        "name": "外滩",
                        "city": "上海",
                        "category": "sight",
                        "day": 1,
                        "duration_minutes": 90,
                    },
                    {
                        "name": "拙政园",
                        "city": "苏州",
                        "category": "sight",
                        "day": 2,
                        "duration_minutes": 90,
                    },
                ]
            )
        ]
    )
    amap = PerCityAmap(
        {
            "上海": [_poi("外滩", 121.49, 31.24)],
            "苏州": [_poi("拙政园", 120.62, 31.33)],  # ~85km from 上海
        }
    )
    agent = PlanningAgent(llm, amap_client=amap, auto_restaurants=False)
    session = run(
        agent.start(
            device_id="d1",
            cities=["南京", "上海", "苏州"],
            days=3,
            preferences="园林",
        )
    )
    transfers = all_transfers(session)
    assert len(transfers) == 2
    # 上海→苏州 两端都有坐标锚点（同为目的地），~85km 同域腿按驾车占位
    hop = transfers[1]
    assert (hop.from_city, hop.to_city, hop.day) == ("上海", "苏州", 2)
    assert hop.mode == "car"
    assert 60 <= hop.duration_minutes <= 180
    assert [c for c in amap.calls] == ["上海", "苏州"]  # origin 无 amap 调用
    assert any("驾车" in a for a in session.assumptions)


def test_v0_poi_day_outside_city_window_is_clamped():
    llm = ScriptedLLM(
        [
            v0_reply(
                [
                    {
                        "name": "西湖",
                        "city": "杭州",
                        "category": "sight",
                        "day": 3,  # wrong: 杭州 window is day 1 only
                        "duration_minutes": 120,
                    },
                    {
                        "name": "拙政园",
                        "city": "苏州",
                        "category": "sight",
                        "day": 2,
                        "duration_minutes": 90,
                    },
                ]
            )
        ]
    )
    agent = PlanningAgent(llm, auto_restaurants=False)  # 城窗断言：占位件除外
    session = run(
        agent.start(
            device_id="d1",
            cities=["北京", "杭州", "苏州"],
            days=3,
            preferences="经典",
        )
    )
    hangzhou = [v for v in non_hotel_visits(session) if v.city == "杭州"]
    assert hangzhou and all(v.day == 1 for v in hangzhou)
    assert any("城市日程" in a for a in session.assumptions)


def test_v0_placeholder_selection_respects_city_windows():
    agent = PlanningAgent(
        ExplodingLLM(),
        amap_client=StubAmap(exc=RuntimeError("amap down")),
        auto_restaurants=False,  # 城窗断言：午餐占位件不带城窗语义
    )
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海", "杭州", "苏州"],
            days=4,
            preferences="无",
        )
    )
    visits = non_hotel_visits(session)
    hangzhou = [v for v in visits if v.city == "杭州"]
    suzhou = [v for v in visits if v.city == "苏州"]
    # 4 天 2 目的地均分窗口：杭州 day1-2、苏州 day3-4（2026-10-30 修复）
    assert hangzhou and all(1 <= v.day <= 2 for v in hangzhou)
    assert suzhou and all(3 <= v.day <= 4 for v in suzhou)
    # 出发城市不再产生任何占位候选（产品规则 2026-10-19）
    assert not [v for v in visits if v.city == "上海"]


def test_placeholder_selection_skips_cross_city_hits():
    """异地命中不进占位（2026-11-02 兵马俑→北京钟楼案补缝）：占位分组
    对非行程城走 ranges.get(city,(1,days)) 兜底默认窗——北京组会被摊
    到西安全程。LLM 失败降级路（PLAN_SELECT_MODE=llm）与选点/回填/
    均衡同口径出局。"""
    items = PlanningAgent._placeholder_selection(
        [
            {"name": "西安钟楼", "city": "西安"},
            {"name": "北京钟楼", "city": "北京", "cross_city_hit": True},
        ],
        days=3,
        ranges={"西安": (1, 3)},
    )
    names = [i["name"] for i in items]
    assert "西安钟楼" in names
    assert "北京钟楼" not in names


def test_v0_solver_failure_delivers_sequenced_with_assumption():
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm, solver=lambda plan, **kw: None)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海", "杭州"],
            days=2,
            preferences="博物馆",
        )
    )
    assert session.state == "ready"
    assert any("求解器未收敛" in a for a in session.assumptions)
    # Degraded solver still ships timed items (fallback sequencing) —
    # 未排 items are invisible to validation and broke transfer-day checks.
    assert all(v.start_time is not None for v in all_visits(session))


# --- LLM degradation (parse retry -> placeholder plan) ---------------------


def test_v0_llm_down_degrades_to_placeholder_plan():
    agent = PlanningAgent(ExplodingLLM(), auto_restaurants=False)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海"],
            days=2,
            preferences="博物馆",
        )
    )
    assert session.state == "ready"
    assert any("LLM 不可用" in a for a in session.assumptions)
    visits = [
        v
        for v in all_visits(session)
        if not (is_hotel_checkin(v) or is_hotel_night(v) or is_hotel_morning(v))
    ]
    assert len(visits) == 4  # four built-in placeholder candidates
    names = {v.name for v in visits}
    assert "上海博物馆" in names
    assert "上海地标" in names


def test_v0_bad_json_retries_once_then_degrades():
    llm = ScriptedLLM(["完全不是 JSON", "也不是什么合法 {JSON"])
    agent = PlanningAgent(llm)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海"],
            days=1,
            preferences="博物馆",
        )
    )
    assert llm.calls == 2  # one attempt + one retry
    assert any("LLM 不可用" in a for a in session.assumptions)
    assert session.plan.days[0].items


# --- conversational iteration (diffs through the pipeline) -----------------


def test_message_move_diff_changes_plan_and_reports_change():
    items = [
        {
            "name": "外滩",
            "city": "上海",
            "category": "sight",
            "day": 1,
            "duration_minutes": 90,
        },  # 出发城市：装配时丢弃
        {
            "name": "故宫",
            "city": "北京",
            "category": "sight",
            "day": 2,
            "duration_minutes": 90,
        },
        {
            "name": "天坛",
            "city": "北京",
            "category": "sight",
            "day": 3,
            "duration_minutes": 60,
        },  # v2
    ]
    llm = ScriptedLLM(
        [
            v0_reply(items),
            edit_reply(
                "已把天坛挪到最后一天", [{"op": "move", "item_id": "v2", "new_day": 4}]
            ),
        ]
    )
    agent = PlanningAgent(llm)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海", "杭州", "北京"],
            days=4,
            preferences="博物馆",
        )
    )
    session, reply, change = run(agent.message(session, "把天坛挪到最后一天"))
    assert "天坛" in reply
    assert change is not None
    assert change.affected_items_count == 1
    assert change.change_summary
    moved = next(i for d in session.plan.days for i in d.items if i.item_id == "v2")
    # Day 4 carries the 北京→上海 return leg in the evening (no in-window
    # train → 17:00 placeholder), so the moved POI keeps the morning slot:
    # 末日 = 活动 + 返程.
    assert moved.day == 4
    assert not hard_errors(session)


def test_selfrepair_recovers_from_hard_violation():
    # Day 1 carries the 上海→杭州 train (08:00 闸后当选 G7503 12:10-13:14；
    # 落地首停 2026-11-01: 入住卡 14:44-15:44，首个观光 ≥15:44=落地+150)；
    # 西湖缩 75' 轻点（2026-11-04 大点闸 >80min 最晚 15:30 开场，15:44
    # 档装不下 120' 大点）；
    # the first diff retimes 西湖 to 10:00 -> violation（10:00-11:15
    # 压在抵达腿与城市侧闸的红区里）-> repair round fixes it（2026-11-08
    # 回归校准：回到引擎原位 15:00——过落地+2.5h 地板，不撞回酒店·
    # 夜间休息 16:45 卡；旧脚本 16:00 会与其重叠成第二个硬违例，把
    # 修复轮两连耗尽）.
    items = [
        {
            "name": "西湖",
            "city": "杭州",
            "category": "sight",
            "day": 1,
            "duration_minutes": 75,
        },
        {
            "name": "拙政园",
            "city": "苏州",
            "category": "sight",
            "day": 2,
            # 60' 轻点：到达日收轻内容口径（≤80min 非街区点不算重磅）；
            # 用 90' 会被到达日轻量终装清扫挪去第 3 天，改变违例画像
            # 烧光脚本回复。
            "duration_minutes": 60,
        },
    ]
    llm = ScriptedLLM(
        [
            v0_reply(items),
            edit_reply(
                "好的", [{"op": "retime", "item_id": "v1", "new_start_time": "10:00"}]
            ),
            repair_reply(
                [{"op": "retime", "item_id": "v1", "new_start_time": "15:00"}]
            ),
        ]
    )
    agent = PlanningAgent(llm)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海", "杭州", "苏州"],
            days=3,
            preferences="博物馆",
        )
    )
    session, reply, change = run(agent.message(session, "西湖改到十点开始"))
    assert llm.calls == 3  # v0 + edit + one repair round
    item = next(i for d in session.plan.days for i in d.items if i.item_id == "v1")
    assert item.start_time == time(15, 0)
    assert change is not None
    assert not hard_errors(session)


def test_selfrepair_exhausted_delivers_half_product():
    items = [
        {
            "name": "西湖",
            "city": "杭州",
            "category": "sight",
            "day": 1,
            # 75' 轻点：11-04 大点闸（>80min 15:30 开场）下 120' 在
            # 15:44 地板档装不下→v1 会被丢弃，修复链无的放矢。
            "duration_minutes": 75,
        },
        {
            "name": "拙政园",
            "city": "苏州",
            "category": "sight",
            "day": 2,
            "duration_minutes": 90,
        },
    ]
    # 违例时刻压着铁律 4 缓冲线（10:00+75'=11:15，距 12:10 发车 55 分钟
    # <90 衔接缓冲）——75' 在 09:00 起排已合法，修复链须持续违规才走完。
    bad_edit = edit_reply(
        "试试", [{"op": "retime", "item_id": "v1", "new_start_time": "10:00"}]
    )
    bad_repairs = [
        repair_reply([{"op": "retime", "item_id": "v1", "new_start_time": "10:00"}])
        for _ in range(MAX_REPAIR_ROUNDS)
    ]
    llm = ScriptedLLM([v0_reply(items), bad_edit] + bad_repairs)
    agent = PlanningAgent(llm)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海", "杭州", "苏州"],
            days=3,
            preferences="博物馆",
        )
    )
    session, reply, change = run(agent.message(session, "西湖改到十点开始"))
    assert llm.calls == 2 + MAX_REPAIR_ROUNDS  # v0 + edit + 3 repairs
    assert "半成品" in reply
    assert change is not None  # the applied-but-invalid diffs still reported
    assert hard_errors(session)  # rule-4 buffer violation shipped, annotated


def test_message_unknown_item_keeps_plan_unchanged():
    # PipelineError on every round (no valid item id) -> change does not land.
    llm = ScriptedLLM(
        [
            v0_reply(SH_HZ_ITEMS),
            edit_reply("挪一下", [{"op": "move", "item_id": "v999", "new_day": 2}]),
        ]
        + [
            repair_reply([{"op": "move", "item_id": "v999", "new_day": 2}])
            for _ in range(MAX_REPAIR_ROUNDS)
        ]
    )
    agent = PlanningAgent(llm)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海", "杭州"],
            days=2,
            preferences="博物馆",
        )
    )
    before = session.plan.model_copy(deep=True)
    session, reply, change = run(agent.message(session, "随便挪一个"))
    assert "未能生效" in reply
    assert session.plan == before
    assert change is None  # nothing was applied


def test_message_edit_llm_timeout_keeps_conversation_alive():
    # v0 burns attempts 1-2 (placeholder plan), the edit turn burns 3-4:
    # every chat() raises ReadTimeout -> friendly in-band reply, no 502.
    llm = FlakyLLM(failures=4, then="never reached")
    agent = PlanningAgent(llm)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海"],
            days=1,
            preferences="博物馆",
        )
    )
    before = session.plan.model_copy(deep=True)
    session, reply, change = run(agent.message(session, "把豫园挪到第二天"))
    assert llm.calls == 4  # v0 two attempts + edit two attempts
    assert "模型暂时无响应" in reply
    assert session.plan == before
    assert change is None
    assert session.history[-1].role == "assistant"


def test_message_edit_quota_dead_reports_recover_time():
    # 2026-11-11 事故：账户配额死到未来时间点，旧代码泛化回「请再发一次」，
    # 用户反复重试毫无变化。配额死必须照实披露恢复时间，且行程不动。
    llm = QuotaDeadLLM(recover_at="2026-11-15 01:24:32")
    agent = PlanningAgent(llm)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海"],
            days=1,
            preferences="博物馆",
        )
    )
    before = session.plan.model_copy(deep=True)
    session, reply, change = run(agent.message(session, "插入陕西历史博物馆"))
    assert "额度已用尽" in reply
    assert "2026-11-15 01:24:32" in reply
    assert "暂时无响应" not in reply
    assert session.plan == before
    assert change is None
    assert session.history[-1].role == "assistant"


def test_message_edit_quota_dead_without_recover_time():
    llm = QuotaDeadLLM(recover_at=None)
    agent = PlanningAgent(llm)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海"],
            days=1,
            preferences="博物馆",
        )
    )
    session, reply, change = run(agent.message(session, "插入陕西历史博物馆"))
    assert "额度已用尽" in reply
    assert "暂时无响应" not in reply
    assert change is None


def test_message_edit_parse_failure_retried_then_success():
    # Edit draw 1 is unparseable prose -> resampled (v0 loop shape), draw 2
    # delivers a valid diff and it lands. No "请再发一次" punt.
    items = [
        {
            "name": "外滩",
            "city": "上海",
            "category": "sight",
            "day": 1,
            "duration_minutes": 90,
        },
        {
            "name": "豫园",
            "city": "上海",
            "category": "sight",
            "day": 1,
            "duration_minutes": 60,
        },
    ]
    llm = ScriptedLLM(
        [
            v0_reply(items),
            "抱歉我走神了这不是 JSON",
            edit_reply("已删除", [{"op": "remove", "item_id": "v1"}]),
        ]
    )
    agent = PlanningAgent(llm)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海"],
            days=1,
            preferences="博物馆",
        )
    )
    session, reply, change = run(agent.message(session, "删掉外滩"))
    assert llm.calls == 3  # v0 one + edit two (first unparseable)
    assert "已删除" in reply
    assert change is not None


def test_message_edit_parse_failure_exhausted_keeps_conversation_alive():
    # Both edit draws unparseable -> friendly in-band reply, plan untouched.
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS), "走神第一次", "走神第二次"])
    agent = PlanningAgent(llm)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海", "杭州"],
            days=2,
            preferences="博物馆",
        )
    )
    before = session.plan.model_copy(deep=True)
    session, reply, change = run(agent.message(session, "随便改改"))
    assert llm.calls == 3
    assert "没能解析" in reply
    assert session.plan == before
    assert change is None
    assert session.history[-1].role == "assistant"


def test_message_edit_llm_retry_then_success():
    # v0 burns attempts 1-2 (placeholder plan), attempt 3 still stalls,
    # attempt 4 delivers a valid edit -> the diff lands normally.
    llm = FlakyLLM(
        failures=3,
        then=edit_reply("已删除", [{"op": "remove", "item_id": "v1"}]),
    )
    agent = PlanningAgent(llm)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海"],
            days=1,
            preferences="博物馆",
        )
    )
    session, reply, change = run(agent.message(session, "删掉第一个景点"))
    assert llm.calls == 4
    assert "已删除" in reply
    assert change is not None
    assert all(i.item_id != "v1" for d in session.plan.days for i in d.items)


def test_message_raw_exception_leaves_stored_session_intact():
    # 1018h incident: an unclassified exception mid-message used to poison
    # the caller's session (state="planning", plan=None) -> every later
    # message hit the plan-not-None assert with a 500.
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm)
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海", "杭州"],
            days=2,
            preferences="博物馆",
        )
    )
    hist_len = len(session.history)

    class RawBoomLLM:
        name = "raw-boom"

        async def chat(self, messages, *, temperature=0.3, max_tokens=None):
            raise RuntimeError("unclassified backend crash")

    with pytest.raises(RuntimeError):
        run(PlanningAgent(RawBoomLLM()).message(session, "改一下"))

    assert len(session.history) == hist_len  # stored session untouched
    assert session.state == "ready"
    assert session.plan is not None


def test_v0_hours_chain_fills_every_item_across_chunks():
    """2026-10-20 latency fix: more than HOURS_CHUNK missing items run
    in concurrent chunks — every item must still be filled and
    appended to the store."""
    pois = [
        {
            "name": f"景点{idx}",
            "city": "上海",
            "category": "风景名胜",
            "source_poi_id": f"B0000{idx:02d}",
            "location": {"lon": 121.49 + idx * 0.01, "lat": 31.23},
            "address": f"路{idx}",
            "opening_hours": None,
        }
        for idx in range(8)
    ]
    items = [
        {
            "name": f"景点{idx}",
            "city": "上海",
            "day": idx // 2 + 1,
            "duration_minutes": 60,
        }
        for idx in range(8)
    ]
    store = PoiDetailStore()
    amap = DistanceAmap(pois)
    ctrip = CtripStub()
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]),
        amap_client=amap,
        poi_details=store,
        ctrip_hours=ctrip,
        auto_restaurants=False,  # 8.2.4：腿/小时链断言条目数，不插餐厅
    )
    session = run(
        agent.start(
            device_id="d1",
            cities=["杭州", "上海"],
            days=4,
            preferences="博物馆",
        )
    )
    assert session.state == "ready"
    visits = [
        v
        for v in all_visits(session)
        if not (is_hotel_checkin(v) or is_hotel_night(v) or is_hotel_morning(v))
    ]
    assert len(visits) == 8
    assert all(v.opening_hours == "全年全天开放" for v in visits)
    assert len(ctrip.calls) == 8
    assert amap.hours_calls == []  # ctrip hit → v5 never asked
    assert all(store.get(f"B0000{idx:02d}") for idx in range(8))


class _SkeletonAmap(DistanceAmap):
    """TABLE 骨架形态：detail 只带回地址，search 什么都没有。"""

    async def place_hours(self, poi_id):
        self.hours_calls.append(poi_id)
        return {"opening_hours": None, "address": f"回填路{int(poi_id[-2:])}"}

    async def search_hours(self, keyword, city=None):
        self.search_calls.append((keyword, city))
        return {"opening_hours": None, "rating": None}


def test_v0_hours_chain_keeps_address_when_hours_miss():
    """2026-10-28 根因：hours 全链未命中但高德带回地址——地址必须
    回填行程项并落库，不能随 hours 一起丢（TABLE 骨架行库里无地址，
    行程单地址全靠这条链）。"""
    pois = [
        {
            "name": f"景点{idx}",
            "city": "上海",
            "category": "风景名胜",
            "source_poi_id": f"B0000{idx:02d}",
            "location": {"lon": 121.49 + idx * 0.01, "lat": 31.23},
            "address": None,
            "opening_hours": None,
        }
        for idx in range(2)
    ]
    items = [
        {"name": f"景点{idx}", "city": "上海", "day": 1, "duration_minutes": 60}
        for idx in range(2)
    ]
    store = PoiDetailStore()
    amap = _SkeletonAmap(pois)
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]),
        amap_client=amap,
        poi_details=store,
        ctrip_hours=NullCtrip(),
        auto_restaurants=False,
    )
    session = run(
        agent.start(
            device_id="d1",
            cities=["杭州", "上海"],
            days=4,
            preferences="博物馆",
        )
    )
    assert session.state == "ready"
    visits = [
        v
        for v in all_visits(session)
        if not (is_hotel_checkin(v) or is_hotel_night(v) or is_hotel_morning(v))
    ]
    assert len(visits) == 2
    for v in visits:
        idx = int(v.name[-1])
        assert v.address == f"回填路{idx}"  # 链上地址未被 hours 未命中丢弃
        assert v.opening_hours is None
        assert store.get(f"B0000{idx:02d}")["address"] == f"回填路{idx}"


# --- rule 19 carve-out: named edits release pins; deletes hit trip center ---


class UnwantRecorder:
    """trip-item service stub capturing mark_unwanted calls."""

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


def _ready_hz_session(agent):
    """上海→杭州 2 days: departure day is travel-only, so the plan's
    surviving visit is 西湖 (day 2)."""
    session = run(agent.start(device_id="d1", cities=["上海", "杭州"], days=2))
    assert session.state == "clarify"
    session, _, _ = run(agent.message(session, "无特别要求"))
    assert session.state == "ready"
    return session


def test_named_retime_on_pinned_item_applies_and_stays_pinned():
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm)
    session = _ready_hz_session(agent)
    westlake = next(v for v in all_visits(session) if v.name == "西湖")
    westlake.pinned = True
    llm.replies.append(
        edit_reply(
            "已调整",
            [
                {
                    "op": "retime",
                    "item_id": westlake.item_id,
                    "new_start_time": "10:00",
                }
            ],
        )
    )
    session, reply, _ = run(agent.message(session, "把西湖改到 10:00 开始"))
    assert session.state == "ready"
    westlake = next(v for v in all_visits(session) if v.name == "西湖")
    assert westlake.start_time == time(10, 0)
    assert westlake.pinned is True  # re-pin follows the item to its new slot
    assert not hard_errors(session)
    assert "未能生效" not in reply


def test_unnamed_retime_on_pinned_item_rejected_by_rule_19():
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm)
    session = _ready_hz_session(agent)
    westlake = next(v for v in all_visits(session) if v.name == "西湖")
    westlake.pinned = True
    llm.replies.append(
        edit_reply(
            "已调整",
            [
                {
                    "op": "retime",
                    "item_id": westlake.item_id,
                    "new_start_time": "10:00",
                }
            ],
        )
    )
    llm.replies.append(repair_reply([]))  # repair gives up -> half-product
    session, reply, _ = run(agent.message(session, "把那里改到 10:00 开始"))
    westlake = next(v for v in all_visits(session) if v.name == "西湖")
    # Rule 19 fired: the diff was rejected in-pipeline and the violation
    # rides the half-product annotation (exhaustion ships warnings, not
    # silence); the pin itself survives the failed carve-out.
    # 2026-11-16：拒绝文案不再固定为「已被用户确认」（改为推算出的
    # 「已调整」等模型原话直出）——锁行为：钉住卡的时刻不得被这次
    # 无名 retime 改动，钉本身保留。
    assert westlake.start_time != time(10, 0), "钉住卡被无名 retime 改了"
    assert westlake.pinned is True
    assert "确认过的卡" in reply or "pinned" in reply


def test_conversational_remove_syncs_trip_items_only_on_success():
    recorder = UnwantRecorder()
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm, trip_items=recorder)
    session = _ready_hz_session(agent)
    westlake = next(v for v in all_visits(session) if v.name == "西湖")
    westlake.pinned = True  # user names it in the message -> pin release applies
    llm.replies.append(
        edit_reply("已删除", [{"op": "remove", "item_id": westlake.item_id}])
    )
    session, _, _ = run(agent.message(session, "删掉西湖"))
    assert "西湖" not in {v.name for v in all_visits(session)}
    # 2026-11-15 拍板：规划期不写库——排除项记会话，保存时打 EXCLUSION
    assert recorder.calls == []
    assert "西湖" in session.avoid_sites
    _save(agent, session)
    assert [c[0] for c in recorder.calls] == ["西湖"]


def test_failed_removal_never_syncs_trip_items():
    recorder = UnwantRecorder()
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm, trip_items=recorder)
    session = _ready_hz_session(agent)
    llm.replies.append(edit_reply("已删除", [{"op": "remove", "item_id": "v_none"}]))
    llm.replies.append(repair_reply([]))  # no usable repair -> diff never applied
    session, reply, _ = run(agent.message(session, "删掉西湖"))
    assert "未能生效" in reply
    assert "西湖" in {v.name for v in all_visits(session)}
    assert recorder.calls == []


# --- chat wishes land in the trip-center wishlist verbatim (2026-10-24) -----


_ADD_FACE_SHOW = {
    "op": "add",
    "item": {
        "name": "川剧变脸表演（蜀风雅韵）",
        "city": "杭州",
        "category": "sight",
        "day": 2,
        # 75' 轻点：11-04 大点闸（>80min 15:30 开场）下 day2 返程日
        # 正午窗装不下 90' 大点→加卡会被降级丢弃。
        "duration_minutes": 75,
    },
}


def test_conversational_wish_stored_verbatim_not_model_name():
    svc = TripItemService()
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm, trip_items=svc)
    session = _ready_hz_session(agent)
    iid = session.plan.itinerary_id
    llm.replies.append(edit_reply("已加入", [_ADD_FACE_SHOW], wishes=["看变脸表演"]))
    session, _, _ = run(agent.message(session, "我想看变脸表演"))
    # Plan holds the model-resolved venue…
    assert "川剧变脸表演（蜀风雅韵）" in {v.name for v in all_visits(session)}
    # …but the wishlist keeps the user's own words (rule 2026-10-24).
    _save(agent, session)
    # 保存对账按核心词认到正主 → 这一行进已排期（不再是心愿单态）
    rows = [r for zone in svc.list_groups(iid).values() for r in zone]
    row = next(r for r in rows if r["name"] == "看变脸表演")
    assert row["source"] == "chat"
    assert row["note"].startswith("来自聊天")  # 已安排会追加「（第N天 时刻）」


def test_conversational_wish_syncs_for_english_input():
    svc = TripItemService()
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm, trip_items=svc)
    session = _ready_hz_session(agent)
    iid = session.plan.itinerary_id
    english = "watch the face-changing show"
    llm.replies.append(edit_reply("Added.", [], wishes=[english]))
    msg = "I want to watch the face-changing show"
    session, reply, _ = run(agent.message(session, msg))
    # Wishlist keeps the English verbatim…
    _save(agent, session)
    wish = svc.list_groups(iid)["wishlist"]
    assert [(i["name"], i["source"]) for i in wish] == [(english, "chat")]
    # 2026-11-08 城市闸：多城行程定不出城的专名心愿不硬塞——不排、进
    # 城市追问队列（与中文专名口径一致）。
    assert all(v.name != english for v in all_visits(session))
    assert english in session.pending_wish_cities
    assert "which city" in reply or "哪个城市" in reply or "城市" in reply


def test_wish_captured_without_plan_diff():
    svc = TripItemService()
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm, trip_items=svc)
    session = _ready_hz_session(agent)
    iid = session.plan.itinerary_id
    # 大熊猫 message-1 scenario: reply says it's covered, no diff emitted,
    # the wish alone must still reach the wishlist.
    llm.replies.append(edit_reply("已包含大熊猫", [], wishes=["看大熊猫"]))
    session, _, _ = run(agent.message(session, "我想看大熊猫"))
    assert session.state == "ready"
    _save(agent, session)
    wish = svc.list_groups(iid)["wishlist"]
    assert [(i["name"], i["source"]) for i in wish] == [("看大熊猫", "chat")]


def test_user_named_venue_stored_verbatim():
    svc = TripItemService()
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm, trip_items=svc)
    session = _ready_hz_session(agent)
    iid = session.plan.itinerary_id
    llm.replies.append(edit_reply("已加入", [_ADD_FACE_SHOW], wishes=["蜀风雅韵"]))
    session, _, _ = run(agent.message(session, "我要去蜀风雅韵"))
    # 2026-11-15 拍板：规划期不写心愿行——专名被排进行程，行由保存对账
    # （_sync_planned_rows）落；这里只确认没在规划期偷偷建行。
    assert svc.list_groups() == {} or not any(svc.list_groups().values())
    _save(agent, session)
    iid = session.plan.itinerary_id
    rows = [r for zone in svc.list_groups(iid).values() for r in zone]
    assert any(r["name"] == "蜀风雅韵" for r in rows)


def test_repeated_wish_reuses_row_and_restores_unwanted():
    svc = TripItemService()
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm, trip_items=svc)
    session = _ready_hz_session(agent)
    iid = session.plan.itinerary_id
    svc.create("灵隐寺", source="manual", city="杭州", itinerary_id=iid)
    llm.replies.append(edit_reply("好的", [], wishes=["去灵隐寺"]))
    session, _, _ = run(agent.message(session, "我想去灵隐寺"))
    _save(agent, session)
    rows = [r for zone in svc.list_groups(iid).values() for r in zone]
    assert [r["name"] for r in rows].count("灵隐寺") == 1
    assert [(r["name"], r["source"]) for r in rows] == [("灵隐寺", "manual")]

    row = next(r for r in rows if r["name"] == "灵隐寺")
    svc.update(row["id"], status="unwanted")
    llm.replies.append(edit_reply("好的", [], wishes=["灵隐寺"]))
    session, _, _ = run(agent.message(session, "还是想去灵隐寺"))
    _save(agent, session)
    iid = session.plan.itinerary_id
    rows = [r for zone in svc.list_groups(iid).values() for r in zone]
    assert [r["name"] for r in rows].count("灵隐寺") == 1
    assert [(r["name"], r["source"]) for r in rows] == [("灵隐寺", "manual")]


def test_wishlist_coverage_adds_missing_site_to_plan():
    # 2026-11-08 城市闸后，多城行程里补排走普适品类愿望（博物馆）；
    # 城市心愿（变脸→成都）不再被补排进沪杭行程（见城市闸镜像测试）。
    svc = TripItemService()
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm, trip_items=svc)
    session = _ready_hz_session(agent)
    iid = session.plan.itinerary_id
    svc.create("博物馆", source="chat", itinerary_id=iid, note="来自聊天")
    # A turn with no diffs and no fresh wishes still must close the gap.
    llm.replies.append(edit_reply("好的", []))
    session, _, _ = run(agent.message(session, "谢谢"))
    added = next(v for v in all_visits(session) if v.name == "博物馆")
    assert added.pinned is True
    assert session.state == "ready"
    _save(agent, session)
    rows = [r for zone in svc.list_groups(iid).values() for r in zone]
    assert [r["name"] for r in rows] == ["博物馆"]


def test_wishlist_coverage_skips_already_covered_wish():
    svc = TripItemService()
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm, trip_items=svc)
    session = _ready_hz_session(agent)
    # 「看变脸表演」 is covered by plan item 「川剧变脸表演（蜀风雅韵）」
    # once the wish core (变脸表演) substring-matches — no duplicate add.
    llm.replies.append(edit_reply("已加入", [_ADD_FACE_SHOW], wishes=["看变脸表演"]))
    session, _, _ = run(agent.message(session, "我想看变脸表演"))
    assert [v.name for v in all_visits(session)].count("川剧变脸表演（蜀风雅韵）") == 1


# --- 泛称愿望自动落地 (2026-10-28): single-city trips never ask which city ---


def _single_city_items():
    return [
        {
            "name": "外滩",
            "city": "上海",
            "category": "sight",
            "day": 1,
            "duration_minutes": 90,
        },
        {
            "name": "豫园",
            "city": "上海",
            "category": "sight",
            "day": 2,
            "duration_minutes": 60,
        },
    ]


def _ready_single_city_session(agent):
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=2, preferences="亲子")
    )
    assert session.state == "ready"
    return session


def test_category_wish_single_city_records_city_without_asking():
    """泛称愿望（喝茶这类品类/活动）单城自动落地，行名保持原话。

    2026-12-05 分界：「博物馆人文」是偏好问答的风格选项词（
    PREFERENCE_STYLE_OPTIONS），从聊天道拾到也不建行——原用例拿它当泛称
    愿望样本，与 12-05 拍板撞车，改用同为泛称的「喝茶」（76a8a725 原始
    例子之一）。风格选项不建行由 test_pref_split 单独盯。
    """
    svc = TripItemService()
    llm = ScriptedLLM([v0_reply(_single_city_items())])
    agent = PlanningAgent(llm, trip_items=svc)
    session = _ready_single_city_session(agent)
    iid = session.plan.itinerary_id
    llm.replies.append(edit_reply("好的", [], wishes=["喝茶"]))
    session, reply, _ = run(agent.message(session, "我想喝点茶"))
    # 泛称愿望自动记唯一行程城市，行名维持用户原话
    _save(agent, session)
    rows = [r for zone in svc.list_groups(iid).values() for r in zone]
    assert [(r["name"], r["city"]) for r in rows] == [("喝茶", "上海")]
    # 不追问：待答复队列为空，回复里没有城市问句
    assert session.pending_wish_cities == []
    assert "还没确定是哪个城市" not in reply


def test_category_wish_multi_city_stays_cityless_without_asking():
    svc = TripItemService()
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm, trip_items=svc)
    session = _ready_hz_session(agent)
    iid = session.plan.itinerary_id
    llm.replies.append(edit_reply("好的", [], wishes=["喝茶"]))
    session, reply, _ = run(agent.message(session, "我想喝点茶"))
    # 多城留空（就近落实语义），但同样不再追问
    _save(agent, session)
    rows = [r for zone in svc.list_groups(iid).values() for r in zone]
    assert [(r["name"], r["city"]) for r in rows] == [("喝茶", None)]
    assert session.pending_wish_cities == []
    assert "还没确定是哪个城市" not in reply


def test_named_wish_without_city_still_asks():
    svc = TripItemService()
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS)])
    agent = PlanningAgent(llm, trip_items=svc)
    session = _ready_hz_session(agent)
    llm.replies.append(edit_reply("好的", [], wishes=["蜀风雅韵"]))
    session, reply, _ = run(agent.message(session, "我想去蜀风雅韵"))
    # 专名愿望定不出城维持追问——泛称自动落地不外溢到专名
    assert "还没确定是哪个城市" in reply


# --- wishlist absorption at v0 (2026-10-23 心愿单被规划吸收) -----------------


def _wishlist_agent(items):
    """Agent whose trip-center wishlist holds ``[(name, city)]`` entries
    (chat-sourced wishes = 心愿 lane → must_visits pin; manual 手建卡走
    CREATED 次级通道，见 test_manual_created_lane_splits_from_wishlist)."""
    svc = TripItemService()
    for name, city in items:
        svc.create(name, source="chat", city=city)
    return PlanningAgent(ScriptedLLM([v0_reply(SH_HZ_ITEMS)]), trip_items=svc)


def test_v0_absorbs_cityless_universal_wishlist_into_must_visits():
    # 2026-11-08 城市闸：多城行程里无城专名心愿定不出城不排；品类无提示
    # 愿望（博物馆=适合所有城市）照旧吸收。
    agent = _wishlist_agent([("博物馆", None)])
    session = run(
        agent.start(device_id="d1", cities=["上海", "杭州"], days=2, preferences="亲子")
    )
    assert session.state == "ready"
    assert "博物馆" in session.must_visits
    assert any("博物馆" in v.name for v in all_visits(session))
    assert any("心愿单" in a and "博物馆" in a for a in session.assumptions)


def test_absorb_wishlist_skips_unresolved_named_in_multi_city():
    # 2026-11-08 城市闸（用户拍板「只有行程有符合的城市，或者心愿是个
    # 适合所有城市的心愿才放进行程里」）：无城专名心愿定不出城 → 不排
    # 且披露，不再照旧吸收。
    agent = _wishlist_agent([("李子坝站", None)])
    session = run(
        agent.start(device_id="d1", cities=["上海", "杭州"], days=2, preferences="亲子")
    )
    assert session.must_visits == []
    assert "李子坝站" not in {v.name for v in all_visits(session)}
    assert any("李子坝站" in a and "定不出城市" in a for a in session.assumptions)


def test_absorb_wishlist_hinted_wish_off_trip_skipped():
    # 2026-11-08 城市闸：愿望先吃 WISH_CITY_HINTS——看变脸表演提示成都，
    # 不再无城绕闸就近塞进沪杭行程；提示城写回心愿单（空城行自愈）。
    # 载体=变脸（2026-11-12 类级修订后提示表只剩独一地专名/地域剧种；
    # 喝茶等活动类已出表，走品类通道）。
    agent = _wishlist_agent([("看变脸表演", None)])
    session = run(
        agent.start(device_id="d1", cities=["上海", "杭州"], days=2, preferences="亲子")
    )
    assert session.must_visits == []
    assert any("变脸" in a and "成都" in a for a in session.assumptions)
    row = next(
        r
        for r in agent._trip_items.list_groups()["wishlist"]
        if r["name"] == "看变脸表演"
    )
    assert (row.get("city") or "") == "成都"


def test_absorb_wishlist_category_hint_in_trip_pins_city():
    # 提示城在行程 → 吸收并钉到该城（site_cities 落天用）。载体=看变脸
    # 表演（提示表 2026-11-12 类级修订后只剩独一地专名/地域剧种）。
    svc = TripItemService()
    svc.create("看变脸表演", source="chat")
    llm = ScriptedLLM(
        [
            v0_reply(
                [
                    {
                        "name": "宽窄巷子",
                        "city": "成都",
                        "category": "sight",
                        "day": 1,
                        "duration_minutes": 90,
                    }
                ]
            )
        ]
    )
    agent = PlanningAgent(llm, trip_items=svc)
    session = run(
        agent.start(device_id="d1", cities=["成都", "西安"], days=2, preferences="亲子")
    )
    assert "看变脸表演" in session.must_visits
    assert session.site_cities.get("看变脸表演") == "成都"


def test_absorb_wishlist_unresolved_named_in_single_city_absorbs():
    # 单城行程唯一城即其城：定不出城的专名心愿保持空城就近落实语义。
    agent = _wishlist_agent([("李子坝站", None)])
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=2, preferences="亲子")
    )
    assert "李子坝站" in session.must_visits


def test_v0_absorbed_wishlist_is_pinned():
    agent = _wishlist_agent([("博物馆", None)])
    session = run(
        agent.start(device_id="d1", cities=["上海", "杭州"], days=2, preferences="亲子")
    )
    absorbed = next(v for v in all_visits(session) if "博物馆" in v.name)
    assert absorbed.pinned is True


def test_manual_created_lane_splits_from_wishlist():
    """CREATED 梯（2026-11-08 拍板「低于心愿、高于其它TAG」）：manual 手建
    卡不进 must_visits 强钉——落 created_sites 次级通道；chat 心愿照钉。
    （2026-11-08 城市闸后手建卡也看城市：给卡标行程内城市以保持测通道。）"""
    svc = TripItemService()
    svc.create("李子坝站", source="manual", city="上海")
    svc.create("西湖", source="chat", city="杭州")
    agent = PlanningAgent(ScriptedLLM([v0_reply(SH_HZ_ITEMS)]), trip_items=svc)
    session = run(
        agent.start(device_id="d1", cities=["上海", "杭州"], days=2, preferences="亲子")
    )
    assert "西湖" in session.must_visits
    assert "李子坝站" not in session.must_visits
    assert "李子坝站" in session.created_sites


def test_absorb_wishlist_dedupes_same_site():
    agent = _wishlist_agent([("博物馆", None)])
    session = run(
        agent.start(device_id="d1", cities=["上海", "杭州"], days=2, preferences="亲子")
    )
    assert session.must_visits == ["博物馆"]
    rerun_absorbed, _skip_notes = run(agent._absorb_wishlist(session))
    assert rerun_absorbed == []  # rerun absorbs nothing new


# --- 退役 POI 准入闸（2026-12-07 大明宫遗址博物馆案）----------------------


class _RetiredStore(PoiDetailStore):
    """内存模式 store，只回答「某城×名已下线」——模拟省级 city 的下线行：

    真实库中 ``大明宫遗址博物馆`` 的 city 是 ``陕西``，按「city == 西安」收窄
    会漏；这里直接让 ``nonactive_names(西安)`` 命中它，验证准入闸按名字拦下。
    """

    def __init__(self, retired, city: str):
        super().__init__()
        self._retired = set(retired)
        self._city = city.removesuffix("市")

    def nonactive_names(self, city):
        c = (city or "").removesuffix("市")
        return set(self._retired) if c == self._city else set()

    def candidate_by_name(self, city, name):
        return None


class _WishRows:
    def __init__(self, rows):
        self.rows = rows

    def list_groups(self, *args, **kwargs):
        return {"wishlist": list(self.rows)}

    def update(self, *args, **kwargs):
        pass


def test_absorb_wishlist_skips_retired_poi():
    agent = PlanningAgent(
        ScriptedLLM([]),
        trip_items=_WishRows(
            [{"name": "大明宫遗址博物馆", "city": "西安", "id": "w1"}]
        ),
        poi_details=_RetiredStore({"大明宫遗址博物馆"}, "西安"),
    )
    session = PlanSession(session_id="s1", device_id="d1", cities=["西安"], days=2)
    absorbed, notes = run(agent._absorb_wishlist(session))
    assert absorbed == []
    assert session.must_visits == []
    assert any("大明宫遗址博物馆" in n and "已下线" in n for n in notes)


def test_collect_candidates_skips_retired_must_visit():
    agent = PlanningAgent(
        ScriptedLLM([]), poi_details=_RetiredStore({"大明宫遗址博物馆"}, "西安")
    )
    candidates, assumptions = run(
        agent._collect_candidates(["西安"], ["大明宫遗址博物馆"])
    )
    assert not any(c.get("name") == "大明宫遗址博物馆" for c in candidates)
    assert any("已下线" in a for a in assumptions)


def test_add_must_visits_skips_retired_poi():
    agent = PlanningAgent(
        ScriptedLLM([]), poi_details=_RetiredStore({"大明宫遗址博物馆"}, "西安")
    )
    item = VisitItem(
        item_id="v1", name="兵马俑", city="西安", day=1, duration_minutes=90
    )
    session = PlanSession(
        session_id="s1",
        device_id="d1",
        cities=["西安"],
        days=1,
        state="ready",
        plan=ItineraryPlan(
            itinerary_id="it_t",
            cities=["西安"],
            days=[DayPlan(day=1, base_city="西安", items=[item])],
        ),
    )
    session.must_visits = ["大明宫遗址博物馆"]
    session, summary, reply = run(agent._add_must_visits(session, ["大明宫遗址博物馆"]))
    assert summary is None
    assert "已下线" in reply
    names = {
        i.name for d in session.plan.days for i in d.items if isinstance(i, VisitItem)
    }
    assert "大明宫遗址博物馆" not in names


def test_wishlist_coverage_mirrors_city_gate():
    # 2026-11-08 城市闸镜像：吸收端跳过的行（提示城不在行程 / 多城行程
    # 定不出城的专名心愿）不得从补排端回流成必去；行程内城市照补。
    from app.services.agent.plan import PlanSession
    from app.services.itinerary.models import DayPlan, ItineraryPlan

    class Rows:
        # 2026-11-14 起 list_groups(itinerary_id, device, account, *,
        # include_drafts)——stub 必须吃位置参数
        def list_groups(self, *a, **k):
            return {
                "wishlist": [
                    {"name": "看变脸", "city": None, "id": "w1"},  # 提示城=成都
                    {"name": "李子坝站", "city": None, "id": "w2"},  # 定不出城
                    {"name": "博物馆", "city": "上海", "id": "w3"},  # 在行程
                ]
            }

        def update(self, *a, **k):
            pass  # 提示城写回自愈（看变脸→成都）

    agent = PlanningAgent(ScriptedLLM([]), trip_items=Rows())
    item = VisitItem(item_id="v1", name="豫园", city="上海", day=1, duration_minutes=90)
    wall = VisitItem(
        item_id="v2", name="回民街", city="西安", day=2, duration_minutes=60
    )
    session = PlanSession(
        session_id="s1",
        device_id="d1",
        cities=["上海", "西安"],
        days=2,
        state="ready",
        plan=ItineraryPlan(
            itinerary_id="it_t",
            cities=["上海", "西安"],
            days=[
                DayPlan(day=1, base_city="上海", items=[item]),
                DayPlan(day=2, base_city="西安", items=[wall]),
            ],
        ),
    )
    run(agent._ensure_wishlist_coverage(session))
    # 博物馆(上海,在行程)补排；看变脸(提示城=成都,行程外)/李子坝站(定
    # 不出城)不回流
    names = {
        i.name for d in session.plan.days for i in d.items if isinstance(i, VisitItem)
    }
    assert any("博物馆" in n for n in names)
    assert "看变脸" not in names and "李子坝站" not in names


def test_wishlist_coverage_skips_excluded_rows_from_other_itineraries():
    """2026-12-08 it-376f6fa5fa0f 上海 ADD ON 串北京案：输入只说「上海中心
    大厦 ADD ON DAY8 MORNING」，全量重排后的铁律19 却在 incompatible 的
    北京第1天/西安第4天报「必去/钉住条目未排入时刻」。根因是补排兜底
    _ensure_wishlist_coverage 漏了吸收端 _absorb_wishlist 的两道闸——用户
    明确删掉（EXCLUSION 标记）或清单点掉（avoid_sites）的站点回心愿单后，
    被任何回合的补排扫回、无时刻钉死。补排必须与吸收同口径：这类行永不回流。"""
    from app.services.itinerary.models import DayPlan, ItineraryPlan

    excluded_bj = "北京市东城区王府井商业街区"
    excluded_xa = "西安博物院"
    kept = "博物馆"

    class Rows:
        def list_groups(self, *a, **k):
            return {
                "wishlist": [
                    # 别的行程删掉、回心愿单的行（源码实测 exclusion_flag=True）
                    {
                        "name": excluded_bj,
                        "city": "北京",
                        "id": "w-bj",
                        "exclusion_flag": True,
                        "itinerary_id": "it-5d081f36ea34",
                    },
                    {
                        "name": excluded_xa,
                        "city": "西安",
                        "id": "w-xa",
                        "exclusion_flag": True,
                        "itinerary_id": "it-0b412b052661",
                    },
                    {"name": kept, "city": "上海", "id": "w-ok"},
                ]
            }

        def update(self, *a, **k):
            pass

    agent = PlanningAgent(ScriptedLLM([]), trip_items=Rows())
    item = VisitItem(item_id="v1", name="豫园", city="上海", day=1, duration_minutes=90)
    session = PlanSession(
        session_id="s-sh-addon",
        device_id="d1",
        cities=["北京", "西安", "上海"],
        days=3,
        state="ready",
        avoid_sites=[excluded_xa],  # 另测 avoid 闸：即使无 EXCLUSION 也不回流
        plan=ItineraryPlan(
            itinerary_id="it-376f6fa5fa0f",
            cities=["北京", "西安", "上海"],
            days=[
                DayPlan(day=1, base_city="北京", items=[]),
                DayPlan(day=2, base_city="西安", items=[]),
                DayPlan(day=3, base_city="上海", items=[item]),
            ],
        ),
    )
    run(agent._ensure_wishlist_coverage(session))
    names = {
        i.name for d in session.plan.days for i in d.items if isinstance(i, VisitItem)
    }
    # 上海行程内、未删的心愿照补；两条被排除的异地心愿一条都不回流。
    assert any(kept in n for n in names)
    assert not any(excluded_bj in n for n in names)
    assert not any(excluded_xa in n for n in names)


def test_wishlist_coverage_reads_account_owned_rows():
    """2026-11-22 F2 同型补齐：常规消息轮的心愿补排兜底（_ensure_wishlist_coverage）
    的 docstring 承诺 same filter as _absorb_wishlist，账号归属口径必须一致。
    登录账号在别的设备建的心愿（owner_account_id 有值、owner_device_id 不同），
    此前这里两参读口读不到 → 静默漏排且无披露。修复：第三参传 session.account_id，
    list_groups 的 _mine 谓词据此把本账号跨设备行算作「我的」。"""
    seen: list[tuple] = []

    class Spy(TripItemService):
        def list_groups(self, *args, **kwargs):
            seen.append(args)
            return super().list_groups(*args, **kwargs)

    spy = Spy()
    spy.create(
        "博物馆",
        source="chat",
        city="上海",
        owner_device_id="old-device",
        owner_account_id="alice",
    )
    agent = PlanningAgent(ScriptedLLM([]), trip_items=spy)
    item = VisitItem(item_id="v1", name="豫园", city="上海", day=1, duration_minutes=90)
    session = PlanSession(
        session_id="s-acct-cov",
        device_id="new-device",
        account_id="alice",
        cities=["上海"],
        days=1,
        state="ready",
        plan=ItineraryPlan(
            itinerary_id="it_t",
            cities=["上海"],
            days=[DayPlan(day=1, base_city="上海", items=[item])],
        ),
    )
    run(agent._ensure_wishlist_coverage(session))
    # 读口收到三参，第三参 = 当前会话登录账号
    assert seen and len(seen[0]) == 3, seen
    assert seen[0][0] is None and seen[0][1] == "new-device" and seen[0][2] == "alice"
    # 跨设备账号心愿被补排进计划（不是静默漏掉）
    names = {
        i.name for d in session.plan.days for i in d.items if isinstance(i, VisitItem)
    }
    assert any("博物馆" in n for n in names), names


def test_absorb_wishlist_skips_items_from_other_cities():
    agent = _wishlist_agent([("故宫", "北京")])
    session = run(
        agent.start(device_id="d1", cities=["上海", "杭州"], days=2, preferences="亲子")
    )
    assert session.must_visits == []
    assert not any("心愿单" in a for a in session.assumptions)
    assert "故宫" not in {v.name for v in all_visits(session)}


# --- start_date 出发日期持久化（2026-10-24，行程卡日期/天气基准）--------------


def test_start_date_flows_into_plan():
    agent = _wishlist_agent([("李子坝站", None)])
    session = run(
        agent.start(
            device_id="d1",
            cities=["上海", "杭州"],
            days=2,
            preferences="亲子",
            start_date="2026-10-25",
        )
    )
    assert session.state == "ready"
    assert session.start_date == "2026-10-25"
    assert session.plan.start_date == "2026-10-25"  # 随快照持久化的载体


def test_start_date_defaults_to_none():
    agent = _wishlist_agent([("李子坝站", None)])
    session = run(
        agent.start(device_id="d1", cities=["上海", "杭州"], days=2, preferences="亲子")
    )
    assert session.plan.start_date is None


def test_v0_absorbs_only_matching_city_tags():
    agent = _wishlist_agent([("李子坝站", "重庆"), ("西湖", "杭州")])
    session = run(
        agent.start(device_id="d1", cities=["上海", "杭州"], days=2, preferences="亲子")
    )
    assert session.must_visits == ["西湖"]
    assert "李子坝站" not in {v.name for v in all_visits(session)}
    assert any("心愿单" in a and "西湖" in a for a in session.assumptions)


# --- must-visit POI resolution must stay inside the trip's cities -----------


class MustVisitOnlyAmap(StubAmap):
    """Answers only the must-visit lookup; per-city keyword search is empty."""

    def __init__(self, poi: dict) -> None:
        super().__init__(pois=[poi])

    async def search_poi(self, keywords, *, city=None, page=1):
        self.calls.append((keywords, city))
        if keywords == POI_KEYWORD:
            return []  # per-city sight search: no results
        return self.pois


def test_must_visit_resolving_outside_trip_cities_is_rejected():
    """Junk input (a URL) once fuzzy-matched a HK office (将军澳) into a
    Chongqing plan; POIs outside the trip's cities must become placeholders."""
    amap = MustVisitOnlyAmap(
        {
            "name": "NTT Com Asia Limited",
            "city": "香港特别行政区",
            "source_poi_id": "B0FFHF2C40",
            "location": {"lon": 114.27739, "lat": 22.282694},
        }
    )
    agent = PlanningAgent(ScriptedLLM([]), amap_client=amap)
    candidates, assumptions = run(agent._collect_candidates(["重庆"], ["李子坝站"]))
    names = [c["name"] for c in candidates]
    assert "NTT Com Asia Limited" not in names
    assert "李子坝站" in names  # placeholder kept under its own name
    assert any("行程外城市" in a and "香港" in a for a in assumptions)


def test_must_visit_resolving_inside_trip_cities_is_kept():
    amap = MustVisitOnlyAmap(
        {
            "name": "李子坝(地铁站)",
            "city": "重庆市",
            "source_poi_id": "BV10045690",
            "location": {"lon": 106.53766, "lat": 29.552892},
        }
    )
    agent = PlanningAgent(ScriptedLLM([]), amap_client=amap)
    candidates, assumptions = run(agent._collect_candidates(["重庆"], ["李子坝站"]))
    resolved = [c for c in candidates if c["name"] == "李子坝(地铁站)"]
    assert resolved and resolved[0]["source_poi_id"] == "BV10045690"
    assert not any("行程外城市" in a for a in assumptions)


# --- 每时段备选 POI（v2.5.1 gap #17）----------------------------------------


# --- 品类愿望全城落实（2026-10-24 「我想茶馆喝茶」）--------------------------
# 茶馆/咖啡这类愿望不是店名：拿品类关键词走 /place/around 全城拉候选，
# 评分最高（无评分保高德综合序）的一家落实进行程，骨架 APPEND 进 pois。


class AroundAmap(StubAmap):
    """StubAmap + /place/around（关键字+坐标+半径）。"""

    def __init__(self, pois=None, around=None, exc=None):
        super().__init__(pois, exc=exc)
        self._around = around or []
        self.around_calls: list[tuple[str, str, int]] = []

    async def search_poi_around(
        self, keywords, *, location, radius=30000, page=1, offset=25
    ):
        self.around_calls.append((keywords, location, radius))
        return list(self._around)


_TEA_FAMOUS = {
    "name": "湖畔居茶楼",
    "city": "杭州",
    "category": "餐饮服务;茶艺馆;茶艺馆",
    "source_poi_id": "B-TEA-TOP",
    "location": {"lon": 120.15, "lat": 30.25},
    "address": "北山街",
    "rating": "4.7",
}

_TEA_PLAIN = {
    "name": "巷口茶馆",
    "city": "杭州",
    "category": "餐饮服务;茶艺馆;茶艺馆",
    "source_poi_id": "B-TEA-LOW",
    "location": {"lon": 120.10, "lat": 30.20},
    "address": "某路1号",
    "rating": "4.2",
}


def _teahouse_session(amap, store, svc, wish, cities=("上海", "杭州")):
    """Ready session（默认上海→杭州）；第二天那张卡带坐标充当搜索圆心，
    心愿单里有 ``wish``，下一轮 edit 回复已就位。

    ``SH_HZ_ITEMS`` 是沪杭线的剧本；跑到沪蓉线时换 ``SH_CD_ITEMS``——
    2026-11-22 城市日一致性之后，沪蓉行程里的杭州卡会被判混城移出（旧
    fixture 靠这张错城卡充当圆心，是同一个 bug 的测试侧倒影）。
    """
    items = SH_CD_ITEMS if "成都" in cities else SH_HZ_ITEMS
    anchor_name = "宽窄巷子" if "成都" in cities else "西湖"
    llm = ScriptedLLM([v0_reply(items)])
    # auto_restaurants=False：本组断言 amap 调用形状/餐窗落位，自动午餐
    # 搜索（餐厅）与占位件会污染口径（午餐保底 2026-10-31）
    agent = PlanningAgent(
        llm, amap_client=amap, poi_details=store, trip_items=svc, auto_restaurants=False
    )
    session = run(agent.start(device_id="d1", cities=list(cities), days=2))
    assert session.state == "clarify"
    session, _, _ = run(agent.message(session, "无特别要求"))
    assert session.state == "ready"
    anchor = next(v for v in all_visits(session) if v.name == anchor_name)
    anchor.location = GeoPoint(lon=120.15, lat=30.25)
    svc.create(wish, source="chat", itinerary_id=session.plan.itinerary_id)
    llm.replies.append(edit_reply("好的", []))
    return agent, session


def test_category_search_keyword_detection():
    assert _category_search_keyword("喝茶") == "茶馆"
    assert _category_search_keyword("我想去喝咖啡") == "咖啡馆"
    assert _category_search_keyword("泡茶") == "茶馆"
    assert _category_search_keyword("找家茶馆坐坐") == "茶馆"
    # 专名/非品类愿望不走全城搜索
    assert _category_search_keyword("看变脸表演") is None
    assert _category_search_keyword("蜀风雅韵") is None


# --- 行程单模糊去重 (2026-10-24) -------------------------------------------


def _dup_visit(
    name: str,
    *,
    day: int = 2,
    poi: str | None = None,
    pinned: bool = False,
    city: str = "成都",
) -> VisitItem:
    return VisitItem(
        item_id=f"v-{name}",
        name=name,
        city=city,
        day=day,
        poi_id=poi,
        pinned=pinned,
        category="sight",
        duration_minutes=60,
    )


def test_site_dup_strips_intent_verbs_on_both_sides():
    # 线上事故对：变脸表演（川剧） vs 看变脸表演 —— 裸 _same_site 漏判
    assert _site_dup("看变脸表演", "变脸表演（川剧）")
    assert _site_dup("去喝茶", "茶馆喝茶")
    # 不同城市的具体站点不许误伤
    assert not _site_dup("成都博物馆", "重庆博物馆")
    assert not _site_dup("西湖", "外滩")


def test_dedupe_visit_keepers_merges_verb_and_venue_variants():
    first = _dup_visit("变脸表演（川剧）", pinned=True, city="成都")
    second = _dup_visit("看变脸表演", pinned=True, city="未标注")
    keepers, dropped = _dedupe_visit_keepers([first, second])
    assert [k.name for k in keepers] == ["变脸表演（川剧）"]
    assert dropped == ["看变脸表演"]


def test_dedupe_visit_keepers_richer_twin_wins_either_order():
    poor = _dup_visit("变脸表演", city="未标注")
    rich = _dup_visit("看变脸表演", poi="B-1", city="成都")
    keepers, dropped = _dedupe_visit_keepers([poor, rich])
    assert [k.item_id for k in keepers] == [rich.item_id]
    assert dropped == ["变脸表演"]
    keepers2, dropped2 = _dedupe_visit_keepers([rich, poor])
    assert [k.item_id for k in keepers2] == [rich.item_id]
    assert dropped2 == ["变脸表演"]


def test_dedupe_visit_keepers_keeps_distinct_sites():
    a = _dup_visit("成都博物馆", city="成都")
    b = _dup_visit("重庆博物馆", day=1, city="重庆")
    c = _dup_visit("重庆老街", day=1, city="重庆")
    keepers, dropped = _dedupe_visit_keepers([a, b, c])
    assert len(keepers) == 3
    assert dropped == []


def test_category_wish_resolves_city_famous_around_pick():
    # 2026-11-08 城市闸后，「空城就近落实」的载体换成无城市提示的品类
    # 愿望（逛夜市）——喝茶 2026-11-12 起同为无提示品类（产茶区通用，
    # 见 test_teahouse_wish_lands_in_trip_tea_city）。
    svc = TripItemService()
    amap = AroundAmap(around=[_TEA_PLAIN, _TEA_FAMOUS])
    store = PoiDetailStore()
    agent, session = _teahouse_session(amap, store, svc, "逛夜市")
    session, reply, _ = run(agent.message(session, "谢谢"))
    # 圆心=西湖坐标，关键词=夜市
    assert amap.around_calls == [("夜市", "120.150000,30.250000", 30000)]
    added = next(v for v in all_visits(session) if v.name == "逛夜市")
    assert added.category == "food"
    assert added.pinned is True
    assert added.poi_id == "B-TEA-TOP"
    assert (added.location.lon, added.location.lat) == (120.15, 30.25)
    assert "湖畔居茶楼" in reply
    # 落实出的城市写回心愿行城市列（2026-11-12 起兜底网重加回钉
    # must_visits，已落排行翻 scheduled——同 sync 路径语义，wishlist
    # 不再滞留已安排行——断言跨组取行）
    iid = session.plan.itinerary_id
    assert _wish_row(svc, iid, "逛夜市")["city"] == "杭州"
    # 骨架 APPEND 进 pois（store 内存态）：名称/坐标/类别，food 归类
    row = store._memory.get("B-TEA-TOP")
    assert row is not None
    assert row["name"] == "湖畔居茶楼"
    assert row["city"] == "杭州"
    assert row["category"] == "food"
    assert row["location"] == (120.15, 30.25)


def test_category_wish_without_ratings_keeps_amap_order():
    # 两家都无评分：max 取首位 → 保持高德综合排序（权重≈知名度）自然序
    plain = {**_TEA_PLAIN, "rating": None}
    famous = {**_TEA_FAMOUS, "rating": None}
    amap = AroundAmap(around=[plain, famous])
    store = PoiDetailStore()
    agent, session = _teahouse_session(amap, store, TripItemService(), "逛夜市")
    session, _, _ = run(agent.message(session, "谢谢"))
    added = next(v for v in all_visits(session) if v.name == "逛夜市")
    assert added.poi_id == "B-TEA-LOW"


def test_category_wish_falls_back_to_text_search_when_around_misses():
    amap = AroundAmap(pois=[_TEA_FAMOUS], around=[])
    store = PoiDetailStore()
    agent, session = _teahouse_session(amap, store, TripItemService(), "逛夜市")
    session, reply, _ = run(agent.message(session, "谢谢"))
    assert amap.around_calls  # around 先试，未命中
    added = next(v for v in all_visits(session) if v.name == "逛夜市")
    assert added.poi_id == "B-TEA-TOP"
    assert "湖畔居茶楼" in reply
    assert store._memory.get("B-TEA-TOP", {}).get("category") == "food"


def test_named_wish_skips_citywide_search():
    # 专名愿望不做全城 around 扫描：提示城定成都（在行程），文本搜索
    # 落空 → 占位卡，around 池里的店不得冒充
    amap = AroundAmap(around=[_TEA_FAMOUS])
    store = PoiDetailStore()
    agent, session = _teahouse_session(
        amap, store, TripItemService(), "看变脸表演", cities=("上海", "成都")
    )
    session, _, _ = run(agent.message(session, "谢谢"))
    assert amap.around_calls == []
    assert any(v.name == "看变脸表演" for v in all_visits(session))
    assert store._memory.get("B-TEA-TOP") is None


def test_teahouse_wish_lands_in_trip_tea_city():
    # 喝茶=活动类愿望（2026-11-12 类级修订：产茶区通用，不再提示钉成都）：
    # 沪杭行程圆心就近落实，哪座城有茶供给落哪座城——杭州茶楼命中。
    svc = TripItemService()
    amap = AroundAmap(around=[_TEA_FAMOUS])
    store = PoiDetailStore()
    agent, session = _teahouse_session(amap, store, svc, "喝茶")
    session, _, _ = run(agent.message(session, "谢谢"))
    # 圆心=西湖坐标，关键词=茶馆（跨城硬拉成都站点的旧特判已随提示表移除）
    assert amap.around_calls == [("茶馆", "120.150000,30.250000", 30000)]
    # 允许 v0 景点拉取/缺坐标回填等专名查询，不得有「茶馆」文本搜索旁路
    assert all(k != "茶馆" for k, _ in amap.calls)
    added = next(v for v in all_visits(session) if v.name == "喝茶")
    assert added.category == "food"
    assert added.city == "杭州"
    assert added.poi_id == "B-TEA-TOP"
    iid = session.plan.itinerary_id
    # 落实城市写回心愿行（杭州，非成都）
    assert _wish_row(svc, iid, "喝茶")["city"] == "杭州"


def test_named_wish_city_hint_routes_to_chengdu():
    # 变脸一般是成都：专名愿望同样吃到城市提示
    opera = {
        "name": "蜀风雅韵剧院",
        "city": "成都",
        "category": "风景名胜",
        "source_poi_id": "B-OPERA-1",
        "location": {"lon": 104.06, "lat": 30.57},
    }
    amap = AroundAmap(pois=[opera])
    store = PoiDetailStore()
    agent, session = _teahouse_session(
        amap, store, TripItemService(), "看变脸表演", cities=("上海", "成都")
    )
    session, _, _ = run(agent.message(session, "谢谢"))
    assert amap.around_calls == []
    # 2026-10-30 深夜拍板：落实为真实 POI 的专名心愿，条目用 POI 正名
    added = next(v for v in all_visits(session) if v.name == "蜀风雅韵剧院")
    assert added.city == "成都"
    assert added.poi_id == "B-OPERA-1"


def test_poi_library_hit_skips_amap():
    # 「先去POIS里找」：底库已收录的店直接用，不打高德（2026-11-08 城市
    # 闸后载体换成无提示品类愿望逛夜市；喝茶 2026-11-12 起同为无提示品类）
    store = PoiDetailStore()
    store._memory["B-NM-LIB"] = {
        "city": "杭州",
        "name": "武林夜市",
        "category": "food",
        "location": (120.15, 30.25),
        "source": "amap",
    }
    svc = TripItemService()
    amap = AroundAmap(around=[_TEA_FAMOUS])
    agent, session = _teahouse_session(amap, store, svc, "逛夜市")
    session, reply, _ = run(agent.message(session, "谢谢"))
    assert amap.around_calls == []
    # 仅 v0 景点拉取 + 条目缺坐标回填的专名查询（backfill 2026-10-28）
    assert all(
        k == POI_KEYWORD or k in {v.name for v in all_visits(session)}
        for k, _ in amap.calls
    )
    added = next(v for v in all_visits(session) if v.name == "逛夜市")
    assert added.poi_id == "B-NM-LIB"
    assert added.pinned is True
    assert "POI 底库" in reply
    iid = session.plan.itinerary_id
    # 落排行翻 scheduled（2026-11-12 兜底网回钉 must_visits 后同 sync 路径
    # 语义），跨组取行
    assert _wish_row(svc, iid, "逛夜市")["city"] == "杭州"


# --- 聊天心愿城市解析：提示表→POIS 底库→高德全国→问用户（2026-10-24）--------


def _wish_sync_session(wishes, *, amap=None, store=None, cities=("上海", "杭州")):
    """Ready session，下一轮 edit 回复带 wishes（走 sync 链路，非直接
    svc.create），返回 (agent, session, svc, llm)。"""
    amap = amap if amap is not None else AroundAmap(pois=[])
    store = store if store is not None else PoiDetailStore()
    svc = TripItemService()
    llm = ScriptedLLM([v0_reply(SH_HZ_ITEMS), edit_reply("好的", [], wishes=wishes)])
    agent = PlanningAgent(llm, amap_client=amap, poi_details=store, trip_items=svc)
    session = run(agent.start(device_id="d1", cities=list(cities), days=2))
    session, _, _ = run(agent.message(session, "无特别要求"))
    assert session.state == "ready"
    _SESSIONS.append((agent, session))  # 供 _wish_row 做保存物化
    return agent, session, svc, llm


def _wish_row(svc, iid, name):
    _flush(svc, iid)
    rows = [r for g in svc.list_groups(iid).values() for r in g if r["name"] == name]
    return rows[0] if rows else None


def test_chat_name_wish_hint_out_of_trip_recorded_not_forced():
    # 专名愿望「看变脸表演」聊天入库：提示表定成都；成都不在行程 →
    # 不跨城硬塞，心愿单挂成都并回复提示
    agent, session, svc, _ = _wish_sync_session(["看变脸表演"])
    session, reply, _ = run(agent.message(session, "我想看变脸表演"))
    iid = session.plan.itinerary_id
    assert _wish_row(svc, iid, "看变脸表演")["city"] == "成都"
    assert all(v.name != "看变脸表演" for v in all_visits(session))
    assert "已记入心愿单（成都" in reply
    assert "未含成都" in reply


def test_chat_teahouse_wish_universal_lands_nearby():
    # 2026-11-12 类级修订：喝茶是产茶区通用活动类（同逛夜市口径）——
    # 提示表已移除茶类钉城，空城愿望行程内就近落实，行记落实城市。
    amap = AroundAmap(pois=[_TEA_FAMOUS])
    agent, session, svc, _ = _wish_sync_session(["喝茶"], amap=amap)
    session, _, _ = run(agent.message(session, "想喝茶"))
    iid = session.plan.itinerary_id
    added = next(v for v in all_visits(session) if v.name == "喝茶")
    assert added.city == "杭州"
    assert _wish_row(svc, iid, "喝茶")["city"] == "杭州"
    assert session.pending_wish_cities == []


def test_chat_category_wish_universal_keeps_nearby_fallback():
    # 无提示品类愿望才是「适合所有城市」：多城行程留空就近落实（原
    # 2026-10-28 语义收窄到无提示品类）。
    amap = AroundAmap(pois=[_TEA_FAMOUS])
    agent, session, svc, _ = _wish_sync_session(["逛夜市"], amap=amap)
    session, _, _ = run(agent.message(session, "想逛夜市"))
    iid = session.plan.itinerary_id
    assert any(v.name == "逛夜市" for v in all_visits(session))
    assert _wish_row(svc, iid, "逛夜市")["city"] == "杭州"
    assert session.pending_wish_cities == []


def test_chat_name_wish_resolved_from_poi_library_unique_city():
    # POIS 底库全库精确同名唯一（福州三坊七巷）→ 直接定福州，不打高德
    store = PoiDetailStore()
    store._memory["B-SFQX-FZ"] = {
        "city": "福州",
        "name": "三坊七巷",
        "category": "attraction",
        "location": (119.29, 26.07),
        "source": "amap",
    }
    amap = AroundAmap(pois=[])
    agent, session, svc, _ = _wish_sync_session(["三坊七巷"], amap=amap, store=store)
    session, reply, _ = run(agent.message(session, "想去三坊七巷"))
    iid = session.plan.itinerary_id
    assert _wish_row(svc, iid, "三坊七巷")["city"] == "福州"
    assert ("三坊七巷", None) not in amap.calls  # POIS 已定，没烧全国配额
    assert "未含福州" in reply


def test_chat_name_wish_falls_back_to_nationwide_amap():
    # POIS 未收 → 高德全国 text（city=None）兜底；「杭州市」去尾记杭州
    amap = AroundAmap(
        pois=[
            {
                "name": "灵隐寺",
                "city": "杭州市",
                "category": "风景名胜",
                "source_poi_id": "B-LYS-1",
                "location": {"lon": 120.09, "lat": 30.24},
            }
        ]
    )
    agent, session, svc, _ = _wish_sync_session(["灵隐寺"], amap=amap)
    session, _, _ = run(agent.message(session, "我想去灵隐寺"))
    iid = session.plan.itinerary_id
    assert ("灵隐寺", None) in amap.calls
    assert _wish_row(svc, iid, "灵隐寺")["city"] == "杭州"
    assert session.pending_wish_cities == []


def test_chat_wish_unresolved_asks_then_binds_city_without_llm():
    # 全部落空 → 记追问队列并问用户；下一轮「成都」确定性入账不烧 LLM
    agent, session, svc, llm = _wish_sync_session(["人民公园"])
    session, reply, _ = run(agent.message(session, "我想去人民公园"))
    assert session.pending_wish_cities == ["人民公园"]
    assert "人民公园" in reply and "哪个城市" in reply
    calls = llm.calls
    session, reply2, _ = run(agent.message(session, "成都"))
    iid = session.plan.itinerary_id
    assert llm.calls == calls  # 答复轮不烧 LLM
    assert _wish_row(svc, iid, "人民公园")["city"] == "成都"
    assert session.pending_wish_cities == []
    assert "已记到成都" in reply2


def test_chat_wish_answers_any_and_drop():
    # 「都可以」= 不绑城市（保持放空语义）；「不要了」= 转 unwanted
    agent, session, svc, _ = _wish_sync_session(["人民公园", "银河系景观台"])
    session, _, _ = run(agent.message(session, "想去人民公园和银河系景观台"))
    assert sorted(session.pending_wish_cities) == ["人民公园", "银河系景观台"]
    session, reply, _ = run(agent.message(session, "人民公园都可以"))
    iid = session.plan.itinerary_id
    assert _wish_row(svc, iid, "人民公园")["city"] in (None, "")
    assert "不限城市" in reply
    assert session.pending_wish_cities == ["银河系景观台"]
    session, reply2, _ = run(agent.message(session, "银河系景观台不要了"))
    assert _wish_row(svc, iid, "银河系景观台")["status"] == "unwanted"
    assert session.pending_wish_cities == []
    assert "移除" in reply2


def test_chat_wish_answer_unrecognized_falls_through():
    # 答复认不出（不是城市/都可以/不要了）→ 不吃消息，正常走对话
    agent, session, svc, llm = _wish_sync_session(["人民公园"])
    session, _, _ = run(agent.message(session, "我想去人民公园"))
    calls = llm.calls
    llm.replies.append(edit_reply("好的", []))
    session, reply, _ = run(agent.message(session, "帮我加一天"))
    assert llm.calls > calls  # 走了正常对话流程
    assert session.pending_wish_cities == ["人民公园"]  # 追问保持


# --- 0009：候选库优先 / reason / 餐厅 v0 插入 -------------------------------


class LibraryStore(PoiDetailStore):
    """top_pois_in_city 桩：返回 12 条带富化字段的库候选。"""

    def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
        return [
            {
                "source_poi_id": f"L{i:03d}",
                "name": f"库景点{i}",
                "city": "上海",
                "category": "attraction",
                "address": f"库路{i}",
                "opening_hours": "09:00-17:00",
                "source": "amap",
                "rating": 4.5,
                "rating_count": 1200 + i,
                "tags": ["5a"] if i == 0 else [],
                "best_visit_time": "evening" if i == 0 else "any",
                "suggested_duration_min": 90 if i == 0 else None,
                "indoor": None,
                "rain_ok": None,
                "review_tags": [],
                "intro": "简介" if i == 0 else None,
                "location": (121.4 + i * 0.01, 31.2),
            }
            for i in range(12)
        ]


class EveningLibraryStore(LibraryStore):
    """row0 营业到 21:00：evening/show 型点配 17:00 打烊是自相矛盾
    夹具——无时刻卡终闸（2026-11-03）会按拍板把排不进的傍晚卡移除
    留痕，字段透传类测试要的是「卡在排上时刻的前提下透传」。"""

    def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
        rows = super().top_pois_in_city(city, limit, exclude_food=exclude_food)
        rows[0]["opening_hours"] = "09:00-21:00"
        return rows


def test_v0_library_first_skips_amap_when_stocked():
    amap = StubAmap(AMAP_POIS)
    items = [
        {"name": "库景点0", "city": "上海", "day": 1, "duration_minutes": 60},
        {"name": "库景点1", "city": "上海", "day": 1, "duration_minutes": 60},
    ]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]),
        amap_client=amap,
        poi_details=EveningLibraryStore(),
        auto_restaurants=False,
    )
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=1, preferences="随便")
    )
    # 库存 12 ≥ LIBRARY_MIN_CANDIDATES → 城市候选不烧 amap text
    assert amap.calls == []
    visits = all_visits(session)
    assert {v.name for v in visits} >= {"库景点0", "库景点1"}
    # 库候选的时段属性透传进 VisitItem（solver 8.2.1 联动）
    v0 = next(v for v in visits if v.name == "库景点0")
    assert v0.best_visit_time == "evening"


def test_v0_reason_rolls_into_assumptions():
    items = [
        {
            "name": "外滩",
            "city": "上海",
            "day": 1,
            "duration_minutes": 120,
            "reason": "夜景代表",
        }
    ]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]), amap_client=StubAmap(AMAP_POIS)
    )
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=1, preferences="随便")
    )
    assert any("选点理由" in a and "夜景代表" in a for a in session.assumptions)


def test_v0_auto_inserts_restaurant_for_foodless_day(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "plan_restaurant_search_enabled", True)
    # 新语义（2026-10-31 午餐保底）：无 food 的日子午餐窗先搜顺路餐厅；
    # AMAP_POIS 全是景点（品类闸拦截）→ 落「午饭」占位件保底
    items = [
        {"name": "外滩", "city": "上海", "day": 1, "duration_minutes": 90},
        {"name": "豫园", "city": "上海", "day": 1, "duration_minutes": 90},
    ]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]), amap_client=StubAmap(AMAP_POIS)
    )
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=1, preferences="随便")
    )
    foods = [v for v in all_visits(session) if v.category == "food"]
    # 2026-11-07 晚餐保底：午餐占位之外晚餐窗也落「晚饭」占位件
    assert len(foods) == 2
    assert any(is_lunch_placeholder(f) for f in foods)
    assert any(is_dinner_placeholder(f) for f in foods)
    assert any("午饭时段" in a for a in session.assumptions)


def test_v0_auto_inserts_lunch_restaurant_when_food_candidates(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "plan_restaurant_search_enabled", True)
    # stub 混入真餐饮候选 → 午餐窗插首推顺路餐厅（不再占位）
    food_poi = {
        "name": "绿波廊",
        "city": "上海",
        "category": "餐饮服务;本帮菜",
        "source_poi_id": "B-FOOD-1",
        "location": {"lon": 121.49, "lat": 31.23},
        "address": "城隍庙",
        "rating": "4.6",
    }
    items = [
        {"name": "外滩", "city": "上海", "day": 1, "duration_minutes": 90},
        {"name": "豫园", "city": "上海", "day": 1, "duration_minutes": 90},
    ]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]),
        amap_client=StubAmap([*AMAP_POIS, food_poi]),
    )
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=1, preferences="随便")
    )
    foods = [v for v in all_visits(session) if v.category == "food"]
    # 2026-11-07 拍板「两个餐厅可以一个午餐一个晚餐」：午餐插绿波廊后
    # 晚餐 pass 照跑（不再被「当天已有真餐厅」整段跳过）——同城仅此
    # 一家（_fresh 去重后晚餐无候选）→ 晚餐落占位件保槽。
    lunch = [f for f in foods if f.name == "绿波廊"]
    assert len(lunch) == 1
    assert any(is_dinner_placeholder(f) for f in foods)
    # 2026-11-01 拍板「顺路餐厅不钉死」：系统软锚（非铁律 19）
    assert not lunch[0].pinned and lunch[0].soft_pin
    assert lunch[0].poi_id == "B-FOOD-1"
    # 2026-11-03 拍板开餐硬窗 [11:30, 12:30]（晚餐槽上线后 solver 滑窗
    # 有了第二软餐自由度，11:30 开餐亦合法）
    assert time(11, 30) <= lunch[0].start_time <= time(12, 30)
    assert any("顺路餐厅" in a for a in session.assumptions)


def test_v0_lunch_and_dinner_each_get_their_own_restaurant(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "plan_restaurant_search_enabled", True)
    # 2026-11-07 用户指令「两个餐厅可以一个午餐一个晚餐」：环球中心类
    # 楼内双店日——午餐吃图商快餐、晚餐吃 DB 荐点餐秀，两餐各搜各插，
    # 全局 3 家闸同拍删除（每天午+晚各 1 自然封顶）。
    store = PoiDetailStore()
    store.upsert(
        "REC-D1",
        city="上海",
        name="红鼎宴",
        category="food",
        location=(121.49, 31.23),
        rating=4.7,
        suggested_duration_min=120,
    )
    store._memory["REC-D1"]["tags"] = ["curated", "intl"]
    store._memory["REC-D1"]["best_visit_time"] = "evening"  # 仅晚餐闸
    food_poi = {
        "name": "绿波廊",
        "city": "上海",
        "category": "餐饮服务;本帮菜",
        "source_poi_id": "B-FOOD-1",
        "location": {"lon": 121.49, "lat": 31.23},
        "address": "城隍庙",
        "rating": "4.6",
    }
    items = [
        {"name": "外滩", "city": "上海", "day": 1, "duration_minutes": 90},
        {"name": "豫园", "city": "上海", "day": 1, "duration_minutes": 90},
    ]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]),
        amap_client=StubAmap([*AMAP_POIS, food_poi]),
        poi_details=store,
    )
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=1, preferences="随便")
    )
    foods = [v for v in all_visits(session) if v.category == "food"]
    names = [f.name for f in foods]
    assert "绿波廊" in names  # 午餐真餐厅（amap 顺路）
    assert "红鼎宴" in names  # 晚餐荐点（仅晚市闸挡午餐、晚餐 pass 拾起）
    assert not any(is_dinner_placeholder(f) for f in foods)
    lunch = next(f for f in foods if f.name == "绿波廊")
    dinner = next(f for f in foods if f.name == "红鼎宴")
    assert lunch.start_time < dinner.start_time
    # 餐秀时长 hint：晚餐窗 17:30-19:30 整窗 120min
    assert dinner.duration_minutes == 120


def test_v0_auto_inserts_dinner_placeholder_for_foodless_day(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "plan_restaurant_search_enabled", True)
    # 2026-11-07 用户指令「we need to hv dinner slot as well. create it」：
    # ≥2 景点日午餐占位后晚餐窗仍搜不到餐厅 → 插「晚饭」占位件保槽，
    # 披露走 assumptions（与午餐占位同款口径）。
    items = [
        {"name": "外滩", "city": "上海", "day": 1, "duration_minutes": 90},
        {"name": "豫园", "city": "上海", "day": 1, "duration_minutes": 90},
    ]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]), amap_client=StubAmap(AMAP_POIS)
    )
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=1, preferences="随便")
    )
    foods = [v for v in all_visits(session) if v.category == "food"]
    assert any(is_lunch_placeholder(f) for f in foods)
    assert any(is_dinner_placeholder(f) for f in foods)
    # 占位件均无 poi/坐标：回填与小时链跳过（不烧配额）
    assert all(f.poi_id is None and f.location is None for f in foods)
    assert any("晚饭时段" in a for a in session.assumptions)


def test_v0_dinner_slot_picks_db_rec_food_over_placeholder(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "plan_restaurant_search_enabled", True)
    # 2026-11-07 用户指令「有标记推荐的没进槽位…FIX IT」：DB 荐点餐厅
    # （curated 标，live amap 搜不到）并入晚餐槽候选——无图商餐厅时
    # 点名店直接当晚餐锚，不再落占位件。
    store = PoiDetailStore()
    # 时段要求（2026-11-07 已回写 DB 行）：红鼎宴=晚间餐秀 → 仅晚餐；
    # 午餐槽剔除后由晚餐 pass 拾起（special tags preferred as dinner）
    store.upsert(
        "REC-1",
        city="上海",
        name="红鼎宴",
        category="food",
        location=(121.49, 31.23),
        rating=4.7,
        suggested_duration_min=120,
    )
    store._memory["REC-1"]["tags"] = ["curated", "intl"]
    store._memory["REC-1"]["best_visit_time"] = "evening"
    # 景点 60min×2 的轻日：晚餐窗 17:30-19:30 完整空闲，餐秀 120min
    # hint 才不被 solver 餐弹性压缩（重日压缩到地板是 soft_pin 设计内）
    items = [
        {"name": "外滩", "city": "上海", "day": 1, "duration_minutes": 60},
        {"name": "豫园", "city": "上海", "day": 1, "duration_minutes": 60},
    ]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]),
        amap_client=StubAmap(AMAP_POIS),
        poi_details=store,
    )
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=1, preferences="随便")
    )
    foods = [v for v in all_visits(session) if v.category == "food"]
    hong = [f for f in foods if f.name == "红鼎宴"]
    assert len(hong) == 1
    # 仅晚市闸：红鼎宴不进午餐（午餐照常落占位件），晚餐 pass 拾起
    assert any(is_lunch_placeholder(f) for f in foods)
    # 餐秀时长 hint：120min 入卡（晚餐窗 17:30-19:30 整窗）
    assert hong[0].duration_minutes == 120
    assert not any(is_dinner_placeholder(f) for f in foods)


# --- 午餐保底（2026-10-31 拍板：默认 12:00–13:30，没餐厅就占位） ------------


# --- 午餐保底（2026-10-31 拍板：默认 12:00–13:30，没餐厅就占位） ------------


def test_v0_foodless_day_without_restaurants_gets_lunch_placeholder():
    # 当天把候选池三个 POI 全排掉 → 午餐搜索无候选 → 「午饭」占位件
    items = [
        {"name": "外滩", "city": "上海", "day": 1, "duration_minutes": 60},
        {"name": "豫园", "city": "上海", "day": 1, "duration_minutes": 60},
        {"name": "东方明珠", "city": "上海", "day": 1, "duration_minutes": 60},
    ]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]), amap_client=StubAmap(AMAP_POIS)
    )
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=1, preferences="随便")
    )
    foods = [v for v in all_visits(session) if v.category == "food"]
    # 2026-11-07 晚餐保底：午餐占位 + 晚餐占位各一张
    assert len(foods) == 2
    assert any(is_dinner_placeholder(f) for f in foods)
    ph = next(f for f in foods if is_lunch_placeholder(f))
    assert ph.name == "午饭（自由安排）" and ph.poi_id is None
    # 2026-11-01 拍板「午饭不钉死」：系统软锚（非铁律 19）；2026-11-03
    # 拍板：时长默认 1.5h、可缩至地板 30（晚餐槽上线后 solver 有了第二
    # 软餐自由度，30~90 都合法——地板即契约）
    assert not ph.pinned and ph.soft_pin and ph.duration_minutes >= 30
    assert time(11, 30) <= ph.start_time <= time(12, 30)
    # 占位件不算真 food：晚餐 pass 照常搜索（也无候选）→ 无顺路餐厅假设
    assert not any("顺路餐厅" in a for a in session.assumptions)
    assert any("午饭时段" in a for a in session.assumptions)


def test_plan_lunch_slot_base_is_noon():
    # 终版拍板：基准 12 点开饭（2026-10-31）；时长 1.5h（2026-11-03）→
    # 1h（2026-11-14 用户拍板「1 HOUR DEFAULT AS LUNCH」）
    slot, cont = _plan_lunch_slot(DayPlan(day=1, base_city="上海", items=[]))
    assert slot == (time(12, 0), time(13, 0)) and cont is None


def test_plan_lunch_slot_skips_when_transfer_pushes_past_latest():
    # 交通优先级最高：transfer 09:00–12:00 + 90min 缓冲 → 13:30 起餐
    # 越过 12:30 最晚上限 → 当天不插午餐占位（过午到站不算午饭）
    day = DayPlan(
        day=1,
        base_city="西安",
        items=[
            TransferItem(
                item_id="t1",
                day=1,
                seq=1,
                from_city="成都",
                to_city="西安",
                mode="train",
                start_time=time(9, 0),
                end_time=time(12, 0),
            )
        ],
    )
    assert _plan_lunch_slot(day) is None


def test_plan_lunch_slot_skips_when_shift_too_late():
    # transfer 12:00–14:00 → 顺延 15:30 已不算午饭 → 当天不插占位
    day = DayPlan(
        day=1,
        base_city="西安",
        items=[
            TransferItem(
                item_id="t1",
                day=1,
                seq=1,
                from_city="成都",
                to_city="西安",
                mode="train",
                start_time=time(12, 0),
                end_time=time(14, 0),
            )
        ],
    )
    assert _plan_lunch_slot(day) is None


def test_plan_lunch_slot_splits_overrunning_pinned_visit():
    # 上个行程 11:00–13:00 收尾超 12:30 上限 → 从基准头 12:00 切分，
    # 下半段 13:00（60 分钟午餐收尾后，2026-11-14 拍板）续排
    visit = VisitItem(
        item_id="v1",
        name="博物馆",
        city="上海",
        day=1,
        start_time=time(11, 0),
        end_time=time(13, 0),
        duration_minutes=120,
        pinned=True,
    )
    day = DayPlan(day=1, base_city="上海", items=[visit])
    slot, cont = _plan_lunch_slot(day)
    assert slot == (time(12, 0), time(13, 0))
    assert visit.end_time == time(12, 0) and visit.duration_minutes == 60
    assert cont is not None
    assert cont.item_id == "v1-p2" and cont.name == "博物馆"
    assert (cont.start_time, cont.end_time) == (time(13, 0), time(14, 0))
    assert cont.duration_minutes == 60 and cont.pinned


def test_plan_lunch_slot_pulls_earlier_when_prev_ends_early():
    # 终版拍板（2026-10-31）：前一件早结束 → 跟随提前，最早 11:30
    visit = VisitItem(
        item_id="v1",
        name="博物馆",
        city="上海",
        day=1,
        start_time=time(9, 0),
        end_time=time(11, 0),
        duration_minutes=120,
        pinned=True,
    )
    day = DayPlan(day=1, base_city="上海", items=[visit])
    slot, cont = _plan_lunch_slot(day)
    assert slot == (time(11, 30), time(12, 30)) and cont is None


def test_plan_lunch_slot_follows_prev_end_inside_early_band():
    # 前一件 11:45 结束（11:30–12:00 提前带内）→ 贴其结束开饭
    visit = VisitItem(
        item_id="v1",
        name="美术馆",
        city="上海",
        day=1,
        start_time=time(10, 30),
        end_time=time(11, 45),
        duration_minutes=75,
        pinned=True,
    )
    day = DayPlan(day=1, base_city="上海", items=[visit])
    slot, cont = _plan_lunch_slot(day)
    assert slot == (time(11, 45), time(12, 45)) and cont is None


def test_plan_lunch_slot_follows_prev_end_within_half_hour():
    # 前一件 12:15 结束（12:00–12:30 之间）→ 午餐贴其结束开饭
    visit = VisitItem(
        item_id="v1",
        name="美术馆",
        city="上海",
        day=1,
        start_time=time(11, 30),
        end_time=time(12, 15),
        duration_minutes=45,
        pinned=True,
    )
    day = DayPlan(day=1, base_city="上海", items=[visit])
    slot, cont = _plan_lunch_slot(day)
    assert slot == (time(12, 15), time(13, 15)) and cont is None


def test_plan_lunch_slot_no_earlier_inside_transfer_buffer():
    # 交通优先：transfer 09:30–11:00（缓冲至 12:30）压住提前空间 →
    # 即使前一件 09:00 早结束，午餐也不得提前进缓冲（维持 12:30）
    visit = VisitItem(
        item_id="v1",
        name="博物馆",
        city="西安",
        day=1,
        start_time=time(8, 0),
        end_time=time(9, 0),
        duration_minutes=60,
        pinned=True,
    )
    transfer = TransferItem(
        item_id="t1",
        day=1,
        seq=1,
        from_city="成都",
        to_city="西安",
        mode="train",
        start_time=time(9, 30),
        end_time=time(11, 0),
    )
    day = DayPlan(day=1, base_city="西安", items=[visit, transfer])
    slot, cont = _plan_lunch_slot(day)
    assert slot == (time(12, 30), time(13, 30)) and cont is None


# --- G1：预约制门票提示（名单 v0 兜底） -------------------------------------


def test_reservation_hint_from_seed_list():
    items = [
        {"name": "故宫", "city": "北京", "day": 1, "duration_minutes": 180},
        {"name": "外滩", "city": "上海", "day": 1, "duration_minutes": 90},
    ]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]), amap_client=StubAmap(AMAP_POIS)
    )
    session = run(
        agent.start(device_id="d1", cities=["上海", "北京"], days=2, preferences="随便")
    )
    gugong = [v for v in all_visits(session) if "故宫" in v.name]
    assert gugong and gugong[0].reservation_hint
    assert "提前 7 天" in gugong[0].reservation_hint
    assert any("预约提醒" in a for a in session.assumptions)


# --- 8.1.4：露天属性透传（H5 雨天横幅数据源） -------------------------------


def test_rain_ok_passthrough_for_rain_banner():
    class RainyStore(EveningLibraryStore):
        def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
            rows = super().top_pois_in_city(city, limit, exclude_food=exclude_food)
            rows[0]["rain_ok"] = "no"
            rows[1]["rain_ok"] = "yes"
            return rows

    items = [
        {"name": "库景点0", "city": "上海", "day": 1, "duration_minutes": 60},
        {"name": "库景点1", "city": "上海", "day": 1, "duration_minutes": 60},
    ]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]),
        amap_client=StubAmap(AMAP_POIS),
        poi_details=RainyStore(),
        auto_restaurants=False,
    )
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=1, preferences="随便")
    )
    visits = all_visits(session)
    assert next(v for v in visits if v.name == "库景点0").rain_ok == "no"
    assert next(v for v in visits if v.name == "库景点1").rain_ok == "yes"


def test_en_fields_passthrough_for_bilingual_cards():
    """双语 P1：候选库 _en 字段 → VisitItem 并出（空则 None 前端回退）。"""

    class EnStore(EveningLibraryStore):
        def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
            rows = super().top_pois_in_city(city, limit, exclude_food=exclude_food)
            rows[0]["name_en"] = "Gugong Palace"
            rows[0]["address_en"] = "4 Jingshan Front St"
            rows[0]["intro_en"] = "Imperial palace of Ming and Qing"
            # rows[1] 不给 _en——回退中文路径
            return rows

    items = [
        {"name": "库景点0", "city": "上海", "day": 1, "duration_minutes": 60},
        {"name": "库景点1", "city": "上海", "day": 1, "duration_minutes": 60},
    ]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]),
        amap_client=StubAmap(AMAP_POIS),
        poi_details=EnStore(),
        auto_restaurants=False,
    )
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=1, preferences="随便")
    )
    visits = all_visits(session)
    v0 = next(v for v in visits if v.name == "库景点0")
    assert v0.name_en == "Gugong Palace"
    assert v0.address_en == "4 Jingshan Front St"
    assert v0.intro_en == "Imperial palace of Ming and Qing"
    v1 = next(v for v in visits if v.name == "库景点1")
    assert v1.name_en is None and v1.address_en is None


def test_show_fields_passthrough_for_prefill_card():
    """演出预订 P0（show_booking_design 路径 A）：库行 booking_url（携程
    sight SKU 页）+ entertainment 类别 + show 时段随条目并出——H5 订票
    直达直开成品页，solver 晚间场演档触发。"""

    class ShowStore(EveningLibraryStore):
        def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
            rows = super().top_pois_in_city(city, limit, exclude_food=exclude_food)
            rows[0]["booking_url"] = (
                "https://gs.ctrip.com/html5/you/sight/xian7/136558.html"  # noqa: E501
            )
            rows[0]["category"] = "entertainment"
            rows[0]["best_visit_time"] = "show"
            return rows

    items = [{"name": "库景点0", "city": "上海", "day": 1, "duration_minutes": 60}]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]),
        amap_client=StubAmap(AMAP_POIS),
        poi_details=ShowStore(),
        auto_restaurants=False,
    )
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=1, preferences="随便")
    )
    v0 = next(v for v in all_visits(session) if v.name == "库景点0")
    assert v0.booking_url == "https://gs.ctrip.com/html5/you/sight/xian7/136558.html"
    assert v0.category == "entertainment"  # 演出库行类别以库为准
    assert v0.best_visit_time == "show"


def test_lang_param_persists_on_session():
    """双语 P2：lang=en 落会话；非法 lang 忽略回中文默认。"""
    items = [{"name": "库景点0", "city": "上海", "day": 1, "duration_minutes": 60}]
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]),
        amap_client=StubAmap(AMAP_POIS),
        poi_details=LibraryStore(),
        auto_restaurants=False,
    )
    s = run(
        agent.start(
            device_id="d1",
            cities=["上海"],
            days=1,
            preferences="随便",
            lang="en",
        )
    )
    assert s.lang == "en"
    s2 = run(agent.start(device_id="d2", cities=["上海"], days=1, lang="fr"))
    assert s2.lang is None  # 非法值忽略


class RecordingLLM(ScriptedLLM):
    """捕获 system 消息，验证 lang 指令真正到达 LLM（双语 P2 T4）。"""

    def __init__(self, replies):
        super().__init__(replies)
        self.system_msgs: list[str] = []

    async def chat(self, messages, *, temperature=0.3, max_tokens=None):
        for m in messages:
            if getattr(m, "role", "") == "system":
                self.system_msgs.append(m.content)
        return await super().chat(
            messages, temperature=temperature, max_tokens=max_tokens
        )


def test_lang_en_directive_reaches_llm_system_prompt():
    """lang=en 时 EN 指令进系统提示词；lang 缺省则完全不出现。"""
    items = [{"name": "库景点0", "city": "上海", "day": 1, "duration_minutes": 60}]
    reply = v0_reply(items)

    rec = RecordingLLM([reply])
    agent = PlanningAgent(
        rec,
        amap_client=StubAmap(AMAP_POIS),
        poi_details=LibraryStore(),
        auto_restaurants=False,
    )
    run(
        agent.start(
            device_id="d1",
            cities=["上海"],
            days=1,
            preferences="随便",
            lang="en",
        )
    )
    assert any("LANGUAGE:" in m for m in rec.system_msgs), "EN 指令未达 LLM"

    rec2 = RecordingLLM([reply])
    agent2 = PlanningAgent(
        rec2,
        amap_client=StubAmap(AMAP_POIS),
        poi_details=LibraryStore(),
        auto_restaurants=False,
    )
    run(agent2.start(device_id="d2", cities=["上海"], days=1, preferences="随便"))
    assert not any("LANGUAGE:" in m for m in rec2.system_msgs), "zh 路径不应注入指令"


# --- 2026-10-28 心愿单定城（西湖漏进重庆行程事故门禁）------------------------


def _city_probe_agent(poi_hits, items):
    """带 POI 库定城 stub 的 wishlist agent（[(name, city)] 行）。"""

    class Lib(PoiDetailStore):
        def __init__(self, hits):
            super().__init__(None)  # 无 DB：管线其余方法走降级默认
            self.hits = hits

        def search_keyword(self, *args, **kwargs):
            # city=None = _resolve_wish_city 定城查询（返回库命中）；
            # 带城市 = 候选拉取（返回空，不干扰行程内容）。
            city = args[0] if args else kwargs.get("city")
            return list(self.hits) if city is None else []

        def top_pois_in_city(self, *a, **k):
            return []

    svc = TripItemService()

    for name, city in items:
        svc.create(name, source="chat", city=city)

    agent = PlanningAgent(
        ScriptedLLM([v0_reply(SH_HZ_ITEMS)]),
        trip_items=svc,
        poi_details=Lib(list(poi_hits)),
    )

    return agent, svc


def test_absorb_named_null_city_resolves_outside_trip_skipped():
    """空城专名行（故宫）：库命中同名行→定城北京；不在行程→跳过且行已回填。"""

    agent, svc = _city_probe_agent(
        [{"name": "故宫博物院", "city": "北京市"}],
        [("故宫", None)],
    )

    session = run(
        agent.start(
            device_id="d1", cities=["上海", "杭州"], days=2, preferences="无特别要求"
        )
    )

    assert "故宫" not in session.must_visits

    assert not any("故宫" in v.name for v in all_visits(session))

    _save(agent, session)
    assert svc.list_groups()["wishlist"][0]["city"] == "北京"


def test_absorb_named_null_city_resolves_inside_trip_kept():
    """空城专名行（灵隐寺）：定城杭州在行程内→照常吸收且行已回填。"""

    agent, svc = _city_probe_agent(
        [{"name": "灵隐寺", "city": "杭州市"}],
        [("灵隐寺", None)],
    )

    session = run(
        agent.start(
            device_id="d1", cities=["上海", "杭州"], days=2, preferences="无特别要求"
        )
    )

    assert "灵隐寺" in session.must_visits

    assert session.site_cities.get("灵隐寺") == "杭州"

    _save(agent, session)
    rows = [
        r for zone in svc.list_groups().values() for r in zone if r["name"] == "灵隐寺"
    ]
    assert rows and rows[0]["city"] == "杭州"


def test_resolve_wish_city_library_containment():
    """库名精确未中→双向包含同城唯一即收（西湖→西湖区西湖风景区/杭州）。"""

    class Lib:
        def search_keyword(self, city, names):

            assert names == ["西湖"]

            return [{"name": "西湖区西湖风景区", "city": "杭州市"}]

    agent = PlanningAgent(ScriptedLLM([]), poi_details=Lib())

    assert run(agent._resolve_wish_city("西湖")) == "杭州"


class WestlakeOnlyAmap(StubAmap):
    """只答 must-visit 名查（西湖→杭州真身）；城内候选搜索一律空。"""

    async def search_poi(self, keywords, *, city=None, page=1):

        self.calls.append((keywords, city))

        if keywords != "西湖":
            return []

        return [
            {
                "name": "杭州市西湖风景名胜区",
                "city": "杭州市",
                "source_poi_id": "B001WESTLAKE",
                "location": {"lon": 120.14, "lat": 30.24},
            }
        ]


def test_collect_candidates_same_site_outside_trip_excluded():
    """必去专名真身确在行程外（西湖→杭州，行程重庆）：真排除，不再落名称占位。"""

    agent = PlanningAgent(ScriptedLLM([]), amap_client=WestlakeOnlyAmap())

    candidates, assumptions = run(agent._collect_candidates(["重庆"], ["西湖"]))

    names = [c["name"] for c in candidates]

    assert "西湖" not in names

    assert "杭州市西湖风景名胜区" not in names

    assert any("行程外城市" in a and "杭州" in a for a in assumptions)

    assert not any("按名称占位" in a for a in assumptions)


def test_v0_leg_source_follows_vendor_attr():
    """2026-10-28 一键切图商：客户端标 vendor=baidu 时实测腿不再硬编 amap。"""

    amap = DistanceAmap(AMAP_POIS)

    amap.vendor = "baidu"

    llm = ScriptedLLM([v0_reply(_two_stop_items())])

    agent = PlanningAgent(llm, amap_client=amap, auto_restaurants=False)

    session = run(
        agent.start(
            device_id="d1",
            cities=["杭州", "上海"],
            days=2,
            preferences="博物馆",
        )
    )

    day2 = _day2_visits(session)

    assert day2 and day2[0].leg_source == "baidu"


def test_v0_hours_chain_source_follows_vendor_attr():
    """2026-10-29 一键切图商 hours_source 收口：vendor=baidu 时 hours 链
    ②/③ 标签写 baidu_detail/baidu_search（与 refresh_pois detail/search_tag
    同径），store 行 source 随 vendor——不再硬编 amap_v5_*。"""
    pois = [
        {
            "name": "景点0",
            "city": "上海",
            "category": "风景名胜",
            "source": "baidu",
            "source_poi_id": "B00000000",
            "location": {"lon": 121.49, "lat": 31.23},
            "address": "路0",
            "opening_hours": None,
        }
    ]
    items = [{"name": "景点0", "city": "上海", "day": 1, "duration_minutes": 60}]
    store = PoiDetailStore()
    amap = DistanceAmap(pois)
    amap.vendor = "baidu"
    agent = PlanningAgent(
        ScriptedLLM([v0_reply(items)]),
        amap_client=amap,
        poi_details=store,
        ctrip_hours=NullCtrip(),
        auto_restaurants=False,
    )
    session = run(
        agent.start(device_id="d1", cities=["上海"], days=1, preferences="博物馆")
    )
    assert session.state == "ready"
    visits = non_hotel_visits(session)  # 首日出发卡不是候选条目
    assert visits and visits[0].opening_hours == "09:00-17:00"
    row = store.get("B00000000")
    assert row["hours_source"] == "baidu_detail"
    assert row["source"] == "baidu"


# --- 功能标签愿望词（2026-10-29 批打接线） ------------------------------------


def test_category_search_keyword_show_citywalk_town():
    """玩法愿望 → 高德检索词（演出/步行街/古镇）；变脸类专名愿原样走
    底库名称精确匹配，不吃品类词（既有拍板保持）。"""
    assert _category_search_keyword("看演出") == "演出"
    assert _category_search_keyword("citywalk") == "步行街"
    assert _category_search_keyword("压马路") == "步行街"
    assert _category_search_keyword("逛古镇") == "古镇"
    assert _category_search_keyword("看变脸表演") is None  # 既有拍板不动
    assert _category_search_keyword("蜀风雅韵") is None


def test_category_search_keyword_bilingual_case_insensitive():
    """2026-11-05 SHOW/ENTERTAINMENT 全落风景区事故收口：英文品类愿望
    大小写无关（此前大小写敏感整词漏识别→走专名通道被绑成景区）、
    英文常用词形双语覆盖（对齐 CITY_ALIASES 口径）；entertainment 13
    字符验证长度闸 12→16。专名仍不被劫持。"""
    assert _category_search_keyword("SHOW") == "演出"
    assert _category_search_keyword("Show") == "演出"
    assert _category_search_keyword("shows") == "演出"
    assert _category_search_keyword("ENTERTAINMENT") == "演出"
    assert _category_search_keyword("娱乐") == "演出"
    assert _category_search_keyword("Tea House") == "茶馆"
    assert _category_search_keyword("teahouse") == "茶馆"
    assert _category_search_keyword("COFFEE") == "咖啡馆"
    assert _category_search_keyword("Night Market") == "夜市"
    assert _category_search_keyword("Hot Spring") == "温泉"
    assert _category_search_keyword("ancient town") == "古镇"
    assert _category_search_keyword("喝茶") == "茶馆"  # 既有中文行为不回退
    # 专名不被英文品类词劫持（大写也不行）
    assert _category_search_keyword("蜀风雅韵") is None
    assert _category_search_keyword("Chauffeur driven tour") is None  # >16 长闸


def test_keyword_label_tokens():
    """检索词 → 底库功能标签内核（演出→show、步行街→citywalk、
    古镇→historical_town）；_poi_library_lookup 用它拼标签 tokens。"""
    from app.services.agent.plan import KEYWORD_LABEL_TOKENS, _category_label_tokens

    assert _category_label_tokens("演出") == ["show"]
    assert _category_label_tokens("步行街") == ["citywalk"]
    assert _category_label_tokens("古镇") == ["historical_town"]
    # 茶馆 11-07 起接 tea_experience 档（人民公园=茶体验拍板配套）
    assert _category_label_tokens("茶馆") == ["tea_experience"]
    assert set(KEYWORD_LABEL_TOKENS) == {"演出", "步行街", "古镇", "茶馆"}


# --- refresh_legs 双语 P1 补链（2026-10-30）--------------------------------


class _EnDetailStore:
    """鸭子类型 poi_details：get_by_name 带 _en 字段（库回填后的形态）。"""

    def get(self, source_poi_id):
        return None

    def get_by_name(self, city, name):
        return {
            "poi_id": "B000A7U3C8",
            "address": "文昌路",
            "opening_hours": "09:00-17:00",
            "name_en": "Yu Garden",
            "address_en": "Wenchang Road",
            "intro_en": None,
            "opening_hours_en": None,
        }

    def upsert(self, *args, **kwargs):
        return True


def test_refresh_legs_stamps_en_fields_from_detail_store():
    """打开/重开旧行程（refresh_legs）库读详情把 name_en/address_en 只填空
    并出——英文界面结果卡出英文站名/地址，不回填已有中文 address 语义不变。"""
    from app.services.agent.plan import PlanSession
    from app.services.itinerary.models import DayPlan, ItineraryPlan

    agent = PlanningAgent(
        ScriptedLLM([]), amap_client=None, poi_details=_EnDetailStore()
    )
    item = VisitItem(item_id="v1", name="豫园", city="上海", day=1, duration_minutes=90)
    session = PlanSession(
        session_id="s1",
        device_id="d1",
        cities=["上海"],
        days=1,
        state="ready",
        plan=ItineraryPlan(
            itinerary_id="it_t",
            cities=["上海"],
            days=[DayPlan(day=1, base_city="上海", items=[item])],
        ),
    )
    run(agent.refresh_legs(session))
    assert item.name_en == "Yu Garden"
    assert item.address_en == "Wenchang Road"
    assert item.address == "文昌路"
    assert item.opening_hours == "09:00-17:00"


# --- 换乘日餐厅城市（2026-10-31「上海→西安→上海→西安」案）-----------------


def test_meal_city_at_daytime_landing_moves_dinner_to_arrival_city():
    # day1 醒在上海、航班 09:00–12:00 落西安 → 晚餐窗（17:30 起）人在西安
    day = DayPlan(
        day=1,
        base_city="上海",
        items=[
            TransferItem(
                item_id="t1",
                day=1,
                seq=1,
                from_city="上海",
                to_city="西安",
                mode="flight",
                start_time=time(9, 0),
                end_time=time(12, 0),
            )
        ],
    )
    assert _meal_city_at(day, time(17, 30)) == "西安"
    assert _meal_city_at(day, time(11, 0)) == "上海"  # 午餐窗在落地前 → 出发城
    assert _meal_city_at(day, time(12, 0)) == "西安"  # 恰在落地时刻 → 到达城


def test_meal_city_at_evening_departure_keeps_base_city():
    # 傍晚航班（落地 22:00 晚于晚餐窗）→ 晚饭照旧在出发城吃
    day = DayPlan(
        day=2,
        base_city="西安",
        items=[
            TransferItem(
                item_id="t2",
                day=2,
                seq=1,
                from_city="西安",
                to_city="重庆",
                mode="flight",
                start_time=time(19, 0),
                end_time=time(22, 0),
            )
        ],
    )
    assert _meal_city_at(day, time(17, 30)) == "西安"
    assert _meal_city_at(day, time(22, 30)) == "重庆"  # 落地后 → 到达城


def test_meal_city_at_no_transfer_is_base_city():
    day = DayPlan(day=3, base_city="重庆", items=[])
    assert _meal_city_at(day, time(17, 30)) == "重庆"


def test_meal_city_at_duration_only_transfer_end_derived():
    # end_time 缺失时按 start+duration 推落地时刻
    day = DayPlan(
        day=1,
        base_city="上海",
        items=[
            TransferItem(
                item_id="t1",
                day=1,
                seq=1,
                from_city="上海",
                to_city="西安",
                mode="train",
                start_time=time(9, 0),
                duration_minutes=180,
            )
        ],
    )
    assert _meal_city_at(day, time(12, 0)) == "西安"
    assert _meal_city_at(day, time(11, 59)) == "上海"


def test_v0_transfer_day_dinner_searches_arrival_city():
    # 端到端锁线：沪→西安 换乘日的晚餐检索城必须是到达城西安
    # （旧码按 base_city 搜 → 插出上海七宝晚餐卡=跨城乱序）
    # 2026-11-01 同城优先（用户拍板「不应该有跨城用点」）：stub=诚实
    # 图商 citylimit——西安检索只回西安真点位，上海行绝不被洗进西安。
    amap = StubAmap(
        [
            {
                "name": "大雁塔",
                "city": "西安",
                "category": "风景名胜",
                "source_poi_id": "B000DAYAN1",
                "location": {"lon": 108.96, "lat": 34.22},
                "address": "雁塔南路",
                "opening_hours": "08:00-17:30",
            },
            {
                "name": "回民街",
                "city": "西安",
                "category": "风景名胜",
                "source_poi_id": "B000HMINJ1",
                "location": {"lon": 108.94, "lat": 34.27},
                "address": "北院门",
                "opening_hours": "全天开放",
            },
        ]
    )
    items = [
        {"name": "大雁塔", "city": "西安", "day": 1, "duration_minutes": 90},
        {"name": "回民街", "city": "西安", "day": 1, "duration_minutes": 90},
    ]
    agent = PlanningAgent(ScriptedLLM([v0_reply(items)]), amap_client=amap)
    session = run(
        agent.start(device_id="d1", cities=["上海", "西安"], days=2, preferences="随便")
    )
    # 无餐饮候选 → 晚餐落「晚饭」占位件保槽（2026-11-07 晚餐保底），
    # 占位城=到达城西安（宁缺不插错城店口径不变）
    foods = [v for v in all_visits(session) if v.category == "food"]
    # 2026-11-13「每天午/晚各一张卡；在路上的日子可以豁免」：第 1 天全程
    # 在路上（航班 09:00-12:00）→ 豁免补卡；第 2 天在西安整日 → 午/晚占位
    # 各一张，城一律=西安（宁缺不插错城店口径不变）。
    dinners = [f for f in foods if is_dinner_placeholder(f)]
    assert dinners and all(f.city == "西安" for f in dinners)
    assert all(f.city == "西安" for f in foods)
    # 午餐被 90 分钟衔接缓冲推出窗外不搜；唯一餐厅检索=晚餐、城=西安
    assert amap.calls, "dinner search should have run"
    assert all(city == "西安" for _, city in amap.calls)


# --- 行程总天数修改（2026-11-17「I WANT TWO DAYS TRIP」编辑案）--------------
# 单日行程上用户要 2 天：LLM 的 move 指向新的一天，服务端先把天数补齐再套
# diff——不再出现「已改为2天」+「未能生效（目标第2天不存在）」的自相矛盾。


def _beijing_one_day_session() -> PlanSession:
    """单日北京行程，5 张观光卡（复刻 UAT 现场顺序）。"""

    def visit(idx, name, start, minutes):
        return VisitItem(
            item_id=f"v{idx}",
            name=name,
            city="北京",
            day=1,
            duration_minutes=minutes,
            start_time=start,
            end_time=start,
        )

    items = [
        visit(1, "天安门广场", time(8, 30), 60),
        visit(2, "故宫", time(9, 40), 120),
        visit(3, "慕田峪长城", time(13, 0), 180),
        visit(4, "天坛", time(16, 10), 90),
        visit(5, "颐和园", time(17, 50), 120),
    ]
    plan = ItineraryPlan(
        itinerary_id="it_bj",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=items)],
    )
    return PlanSession(
        session_id="s_bj",
        device_id="d1",
        cities=["北京"],
        days=1,
        state="ready",
        plan=plan,
    )


def test_requested_day_count_edit_lane():
    """改总天数意图识别：trip-length 句子命中；move 目标（第N天/day N）
    与时刻、无关闲聊绝不误判（编辑通道宁缺勿错）。"""
    assert _requested_day_count("I WANT TWO DAYS TRIP", 1) == 2
    assert _requested_day_count("I want a two-day trip", 1) == 2
    assert _requested_day_count("make it 3 days", 1) == 3
    assert _requested_day_count("2 days trip", 1) == 2
    assert _requested_day_count("玩两天", 1) == 2
    assert _requested_day_count("改成3天", 1) == 3
    assert _requested_day_count("2天行程", 1) == 2
    assert _requested_day_count("行程 3 天", 1) == 3
    assert _requested_day_count("2天行程", 2) == 2  # 明确说了相同天数=无变化
    # 增/减量词
    assert _requested_day_count("加一天", 1) == 2
    assert _requested_day_count("多两天", 2) == 4
    assert _requested_day_count("缩短一天", 2) == 1
    assert _requested_day_count("one more day", 1) == 2
    assert _requested_day_count("add a day", 1) == 2
    assert _requested_day_count("shorten to 1 day", 2) == 1
    assert _requested_day_count("cut 1 day", 2) == 1
    # move 目标不是总天数（第N天 / day N 一律掩掉）
    assert _requested_day_count("把天坛挪到第二天", 2) is None
    assert _requested_day_count("move 故宫 to day 2", 2) is None
    assert _requested_day_count("第2天上午去故宫", 2) is None
    # 时刻/无关文本不是天数
    assert _requested_day_count("LEAVE HOTEL ON 11AM", 1) is None
    assert _requested_day_count("无特别要求", 2) is None
    # 裸「N 天」无 trip-length 语境不判天数（编辑通道宁缺勿错；
    # 「11月20日去北京 2 天」这类整句简报走 start/restart 的 _parse_days）
    assert _requested_day_count("11月20日去北京 2 天", 1) is None


def test_message_two_day_request_applies_llm_moves_to_new_day():
    session = _beijing_one_day_session()
    llm = ScriptedLLM(
        [
            edit_reply(
                "已改为 2 天行程：第1天 天安门广场→故宫，第2天 天坛→颐和园",
                [
                    {"op": "move", "item_id": "v3", "new_day": 2},
                    {"op": "move", "item_id": "v4", "new_day": 2},
                    {"op": "move", "item_id": "v5", "new_day": 2},
                ],
            )
        ]
    )
    agent = PlanningAgent(llm)
    session, reply, _ = run(agent.message(session, "I WANT TWO DAYS TRIP"))
    assert "未能生效" not in reply
    assert len(session.plan.days) == 2
    assert session.days == 2
    day2 = next(d for d in session.plan.days if d.day == 2)
    moved_names = {i.name for i in day2.items if isinstance(i, VisitItem)}
    assert {"慕田峪长城", "天坛", "颐和园"} <= moved_names
    assert not hard_errors(session)


def test_message_two_day_request_fallback_split_without_llm_moves():
    """LLM 只回话不给 diff：fallback split 把末日可挪卡均分到新天，
    天数照样扩到 2 天，不交付空天。"""
    session = _beijing_one_day_session()
    llm = ScriptedLLM([edit_reply("好的，改为2天。", [])])
    agent = PlanningAgent(llm)
    session, reply, _ = run(agent.message(session, "I WANT TWO DAYS TRIP"))
    assert "未能生效" not in reply
    assert len(session.plan.days) == 2
    assert session.days == 2
    day1 = next(d for d in session.plan.days if d.day == 1)
    day2 = next(d for d in session.plan.days if d.day == 2)
    assert day1.items and day2.items
    assert not hard_errors(session)


def test_message_one_day_request_trims_empty_trailing_day():
    """「改成一天」：LLM 把第 2 天卡挪回第 1 天后，空尾天自动裁掉。"""
    day1_items = [
        VisitItem(
            item_id="v1",
            name="西湖",
            city="杭州",
            day=1,
            duration_minutes=90,
            start_time=time(9, 0),
            end_time=time(10, 30),
        )
    ]
    day2_items = [
        VisitItem(
            item_id="v2",
            name="灵隐寺",
            city="杭州",
            day=2,
            duration_minutes=90,
            start_time=time(9, 0),
            end_time=time(10, 30),
        )
    ]
    plan = ItineraryPlan(
        itinerary_id="it_hz",
        cities=["杭州"],
        days=[
            DayPlan(day=1, base_city="杭州", items=day1_items),
            DayPlan(day=2, base_city="杭州", items=day2_items),
        ],
    )
    session = PlanSession(
        session_id="s_hz",
        device_id="d1",
        cities=["杭州"],
        days=2,
        state="ready",
        plan=plan,
    )
    llm = ScriptedLLM(
        [edit_reply("已并入一天。", [{"op": "move", "item_id": "v2", "new_day": 1}])]
    )
    agent = PlanningAgent(llm)
    session, reply, _ = run(agent.message(session, "改成一天"))
    assert "未能生效" not in reply
    assert len(session.plan.days) == 1
    assert session.days == 1
    names = {i.name for i in session.plan.days[0].items if isinstance(i, VisitItem)}
    assert {"西湖", "灵隐寺"} <= names
    assert not hard_errors(session)


def test_absorb_wishlist_reads_account_owned_rows():
    """2026-11-22 换设备登录心愿漏排案：登录账号在别的设备建的心愿行
    （owner_account_id=acc-1、owner_device_id=旧设备），此前 _absorb_wishlist
    只读 device 会被 list_groups 过滤掉——看板看得到、规划却不排且无披露。
    修复：与看板同口径，把 session.account_id 作为第三参传进 list_groups。"""
    svc = TripItemService()
    svc.create(
        "成都环球中心",
        source="chat",
        city="成都",
        owner_device_id="old-device",
        owner_account_id="acc-1",
    )
    session = PlanSession(
        session_id="s-acct",
        device_id="new-device",
        account_id="acc-1",
        cities=["成都"],
        days=2,
    )
    agent = PlanningAgent(ScriptedLLM([]), trip_items=svc)
    absorbed, skip_notes = run(agent._absorb_wishlist(session))
    assert "成都环球中心" in absorbed, (absorbed, skip_notes)


def test_absorb_wishlist_account_ownership_is_scoped():
    """反向锚：账号通道不是「放开全量」——别的账号、别的设备的心愿仍
    不得被吸收（USER ID 隔离不被回归破坏）。"""
    svc = TripItemService()
    svc.create(
        "成都环球中心",
        source="chat",
        city="成都",
        owner_device_id="old-device",
        owner_account_id="someone-else",
    )
    session = PlanSession(
        session_id="s-acct2",
        device_id="new-device",
        account_id="acc-1",
        cities=["成都"],
        days=2,
    )
    agent = PlanningAgent(ScriptedLLM([]), trip_items=svc)
    absorbed, _skip = run(agent._absorb_wishlist(session))
    assert "成都环球中心" not in absorbed


def test_start_lands_account_id_before_absorb(monkeypatch):
    """账号在会话创建时落地（不是 API 层事后补）——legacy _generate_v0
    的吸收跑在返回之前，若此时 account_id 还是 None 就读不到跨设备心愿。
    account 归属读取本身由上面两个 _absorb_wishlist 单元测试锁定。"""
    monkeypatch.setenv("TRIP_SOLVER", "legacy")
    agent = PlanningAgent(ScriptedLLM([v0_reply(SH_HZ_ITEMS)]))
    session = run(
        agent.start(
            device_id="new-device",
            cities=["成都"],
            days=2,
            preferences="",
            account_id="acc-1",
        )
    )
    assert session.account_id == "acc-1"
