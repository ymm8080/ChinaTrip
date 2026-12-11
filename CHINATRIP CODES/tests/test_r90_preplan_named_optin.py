# -*- coding: utf-8 -*-
"""生成前清单轮的「点名 opt-in」语义（2026-12-09 用户令 BUG FIX）。

实锤案（it-579aa0f54e9c / 会话 977ab50b）：候选卡打开时用户打字
「shanghai i want to hv 黄浦江游船」——旧口径把这条消息当「追加点名」，
随后默认预选全量（42 个）直接确认生成：点名的游船只是 42 个匿名预选
之一，容量排不下落「想去」、无钉无位；其余 41 个用户从未点名的候选
全部进 must_visits（心愿单/必去）。用户判词：「IT IS THE OPPOSITE
BEHAVIOR」——点名的才必去，沉默≠全选 must。

新语义（2026-12-10 用户令修正「预选不是必去心愿单」，
rounds.py `_answer_plan_site_confirm` / `_confirm_preplan`）——三档分流：
- 打字点名（LLM 读出或 `_NAMED_WISH_RE` 意愿标记 + 底库内核别名确定性
  兜底，LLM 死也成立）= 点名集必去 + 生成后钉住 + 回复点名披露；
- 手工点选/手填/心愿（added + pending_site_wishes）= 心愿单档进
  must_visits（引擎优先排入），回复披露「已加入心愿单」；
- 默认预选 = 只是普通候选：确认名单照旧全量进规划集、被点掉才记排除，
  但不再整份进必去心愿单——引擎按需填充，排不下就是普通推荐没选上。
已排行程的清单轮维持追加/重定义语义，不属本修复。
"""

from __future__ import annotations

import asyncio

from app.services.agent.plan import PlanningAgent, PlanSession
from app.services.itinerary.models import DayPlan, ItineraryPlan, VisitItem

_CITY_ROWS = [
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
        "黄浦江游览（东方明珠码头）",
        "外滩",
        "田子坊",
        "城隍庙",
    )
]

_CRUISE = "黄浦江游览（东方明珠码头）"


class _PreStore:
    """候选池 + LLM 死时的内核别名兜底（match_text_names）。

    core_map：消息文本内核 → 库行名；真实 store 按中英内核匹配，这里
    用子串近似，行为契约一致（文本里出现候选内核 → 绑回候选真名）。
    """

    def __init__(self, core_map: dict[str, str] | None = None):
        self.core_map = core_map or {}

    def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
        return [dict(r) for r in _CITY_ROWS][:limit]

    def display_names_en(self, names):
        return {}

    def match_text_names(self, city, text, **_kw):
        return [
            {"name": name}
            for core, name in self.core_map.items()
            if core in (text or "")
        ]


def _agent(core_map: dict[str, str] | None = None) -> PlanningAgent:
    agent = PlanningAgent.__new__(PlanningAgent)  # 不走重初始化
    agent._poi_details = _PreStore(core_map)
    agent._trip_items = None
    agent._wish_bindings = {}
    return agent


def _session() -> PlanSession:
    return PlanSession(session_id="s-opt", device_id="d", cities=["上海"], days=1)


def _open(agent: PlanningAgent, session: PlanSession) -> None:
    assert agent.open_site_list_preconfirm(session) is True
    assert session.state == "site_confirm"
    assert session.site_list_preconfirm is True
    assert _CRUISE in session.pending_sites


def _fake_generate(agent: PlanningAgent, placed: list[str] | None = None):
    """记录生成时 must/avoid 快照，并装配一份只含 placed 的最小行程。"""
    calls: list[tuple[list, list]] = []

    async def fake_generate(session, *a, **k):
        calls.append((list(session.must_visits or []), list(session.avoid_sites or [])))
        items = [
            VisitItem(
                item_id=f"v{i}",
                name=name,
                category="attraction",
                city="上海",
                day=1,
            )
            for i, name in enumerate(placed or [])
        ]
        session.plan = ItineraryPlan(
            itinerary_id="it-opt",
            cities=["上海"],
            days=[DayPlan(day=1, base_city="上海", items=items)],
        )
        session.state = "ready"
        return session

    agent._generate_v0 = fake_generate  # type: ignore[method-assign]
    return calls


def test_named_message_opts_in_named_only_and_pins() -> None:
    """点名消息：只点到的进必去+钉住，其余预选不默认必去、不记排除。"""
    agent = _agent()
    session = _session()
    _open(agent, session)
    calls = _fake_generate(agent, placed=[_CRUISE])

    async def fake_split(text, sites):
        return [_CRUISE], [], True

    agent._split_site_answer = fake_split  # type: ignore[method-assign]

    session, reply, _change = asyncio.run(
        agent._answer_plan_site_confirm(session, "shanghai i want to hv 黄浦江游船")
    )
    assert calls, "generation must run (opt-in confirm)"
    # 只点到的进必去——其余预选不再是匿名默认必去
    assert calls[0][0] == [_CRUISE]
    # 未点名≠拒绝：不记「不想去」，预选保持默认候选身份、引擎仍可填充
    assert calls[0][1] == []
    # 生成后点名点钉住
    placed = [i for d in session.plan.days for i in d.items]
    assert [(i.name, i.pinned) for i in placed] == [(_CRUISE, True)]
    # 回复点名披露
    assert "必去并钉住" in reply
    assert "黄浦江游览（东方明珠码头）" in reply
    assert session.site_list_preconfirm is False
    assert session.sites_confirmed is True


def test_named_message_llm_dead_uses_core_alias_fallback() -> None:
    """LLM 配额死（R86）时：意愿标记 + 底库内核别名绑回候选真名，同 opt-in。"""
    agent = _agent(core_map={"黄浦江": _CRUISE})
    session = _session()
    _open(agent, session)
    calls = _fake_generate(agent, placed=[_CRUISE])

    async def dead_split(text, sites):
        return [], [], False  # LLM 死：ok=False

    agent._split_site_answer = dead_split  # type: ignore[method-assign]

    session, reply, _change = asyncio.run(
        agent._answer_plan_site_confirm(session, "i want to hv 黄浦江游船")
    )
    assert calls, "deterministic fallback must still opt-in confirm"
    assert calls[0][0] == [_CRUISE]
    assert calls[0][1] == []
    placed = [i for d in session.plan.days for i in d.items]
    assert placed[0].pinned is True


def test_keep_all_confirms_defaults_without_making_them_musts() -> None:
    """纯确认句「可以」= 规划集全量放行（卡面契约），但预选不进必去心愿单。"""
    agent = _agent()
    session = _session()
    _open(agent, session)
    calls = _fake_generate(agent, placed=[])

    session, reply, _change = asyncio.run(
        agent._answer_plan_site_confirm(session, "可以")
    )
    assert calls, "explicit keep-all confirm must generate"
    # 2026-12-10 用户令「预选不是必去心愿单」：默认预选只是普通候选
    assert calls[0][0] == []
    assert calls[0][1] == []
    assert session.pending_sites == []
    assert "已按你确认的景点生成行程" in reply


def test_manual_pick_via_confirm_goes_to_wishlist_tier() -> None:
    """手工点选（added 档，如 API 点选未纳入备选）进心愿单档、回复披露。"""
    agent = _agent()
    session = _session()
    _open(agent, session)
    calls = _fake_generate(agent, placed=["田子坊"])

    session, reply, _change = asyncio.run(
        agent._confirm_preplan(
            session,
            ["上海博物馆", "豫园", _CRUISE, "外滩"],
            [],
            [],
            added=["田子坊"],
        )
    )
    assert calls[0][0] == ["田子坊"]
    assert "心愿单" in reply
    placed = [i for d in session.plan.days for i in d.items]
    # added 档不钉卡（钉卡是点名档的待遇）
    assert [(i.name, i.pinned) for i in placed] == [("田子坊", False)]


def test_preseeded_wish_counts_as_wishlist_tier() -> None:
    """开局吸收的 pending_site_wishes 与手工点选同档：进心愿单、不整份升必去。"""
    agent = _agent()
    session = _session()
    _open(agent, session)
    session.pending_site_wishes = {"上海": ["田子坊"]}
    calls = _fake_generate(agent, placed=["田子坊"])

    session, reply, _change = asyncio.run(
        agent._answer_plan_site_confirm(session, "可以")
    )
    assert calls[0][0] == ["田子坊"]
    assert "已按你确认的景点生成行程" in reply


def test_unparseable_message_without_marker_reasks() -> None:
    """读不出点名且无疑问句外的乱答 → 重问，轮保持打开，绝不默认全选生成。"""
    agent = _agent()
    session = _session()
    _open(agent, session)
    calls = _fake_generate(agent, placed=[])

    async def dead_split(text, sites):
        return [], [], False

    agent._split_site_answer = dead_split  # type: ignore[method-assign]

    session, reply, _change = asyncio.run(
        agent._answer_plan_site_confirm(session, "随便吧你看着办")
    )
    assert not calls, "unparseable answer must not trigger generation"
    assert session.state == "site_confirm"
    assert session.site_list_preconfirm is True
    assert reply


def test_fallback_requires_wish_marker() -> None:
    """无意愿标记的疑问句（「长城人多吗」）不得被确定性兜底当点名。"""
    agent = _agent(core_map={"黄浦江": _CRUISE})
    session = _session()
    _open(agent, session)
    calls = _fake_generate(agent, placed=[])

    async def dead_split(text, sites):
        return [], [], False

    agent._split_site_answer = dead_split  # type: ignore[method-assign]

    session, reply, _change = asyncio.run(
        agent._answer_plan_site_confirm(session, "黄浦江那边人多吗")
    )
    assert not calls, "question-like text must not opt-in confirm"
    assert session.state == "site_confirm"


def test_fallback_rejects_negated_wish_text() -> None:
    """「i don't want 豫园」+ LLM 死：否定闸拦截，绝不反向 opt-in 成必去。"""
    agent = _agent(core_map={"豫园": "豫园"})
    session = _session()
    _open(agent, session)
    calls = _fake_generate(agent, placed=[])

    async def dead_split(text, sites):
        return [], [], False

    agent._split_site_answer = dead_split  # type: ignore[method-assign]

    session, reply, _change = asyncio.run(
        agent._answer_plan_site_confirm(session, "i don't want 豫园")
    )
    assert not calls, "negated text must not opt-in confirm"
    assert session.state == "site_confirm"


def test_explicit_preplan_list_pins_named() -> None:
    """preplan 显式「必去：X」与自由点名同口径：钉住 + 沉默不记排除。"""
    agent = _agent()
    session = _session()
    _open(agent, session)
    calls = _fake_generate(agent, placed=[_CRUISE])

    session, reply, _change = asyncio.run(
        agent._answer_plan_site_confirm(session, "必去：黄浦江游览（东方明珠码头）")
    )
    assert calls[0][0] == [_CRUISE]
    assert calls[0][1] == []
    placed = [i for d in session.plan.days for i in d.items]
    assert placed[0].pinned is True
    assert "必去并钉住" in reply


def test_named_missed_gets_disclosed() -> None:
    """点名但生成没排上：回复如实披露「容量排不下、列入想去」。"""
    agent = _agent()
    session = _session()
    _open(agent, session)
    calls = _fake_generate(agent, placed=[])

    async def fake_split(text, sites):
        return [_CRUISE], [], True

    agent._split_site_answer = fake_split  # type: ignore[method-assign]

    session, reply, _change = asyncio.run(
        agent._answer_plan_site_confirm(session, "i want to hv 黄浦江游船")
    )
    assert calls[0][0] == [_CRUISE]
    assert "容量排不下" in reply
    assert _CRUISE in reply


def test_source_gate_no_smoke_prefix_conditions() -> None:
    """点名 opt-in 是类级语义：源码不得出现 smoke- 前缀闸（用户全局令）。"""
    import pathlib

    rounds = (
        pathlib.Path(__file__).parent.parent
        / "app"
        / "services"
        / "trip_orchestrator"
        / "rounds.py"
    )
    assert b"smoke-" not in rounds.read_bytes()
