# -*- coding: utf-8 -*-
"""it-b9f4df987f5c（2026-12-16）：慕田峪长城在确认序北京第 4 位、却被
心愿吸收序挤到第 9 位而落选（CP-SAT OPTIMAL 下按必去行序删点）。

根因：生成前清单轮 `_confirm_preplan` 的 must_visits = 既有 + 点名 +
手工点选 + 心愿序——心愿行（pending_site_wishes/吸收行）整块尾插，
用户在清单上确认的行序（picked，开轮回复明示「行序即优先级」）不
参与必去行序。同一必去集合内应按 点名 > 手工点选 > 确认序 > 心愿序
> 既有序 重排：集合不变（预选仍不升必去），只恢复确认序删点先后。
离线快照复算（同快照同约束）：确认序下慕田峪长城 Day2 10:08-14:08
在场，让位的是确认尾部潘家园/圆明园 + 未确认的恭王府；旧序下被删
的正是慕田峪长城本身（北京覆盖权重 32 < 天坛 256）。
"""

from __future__ import annotations

import asyncio

from test_r90_preplan_named_optin import _agent, _fake_generate, _open, _session


def test_confirmed_order_beats_wishlist_order_for_must_set():
    """心愿序 ≠ 确认序时，必去行序服从确认序（不改变必去集合）。"""
    agent = _agent()
    session = _session()
    _open(agent, session)
    # 心愿单行序（建行倒序近似）：外滩 > 豫园 > 上海博物馆
    session.pending_site_wishes = {"上海": ["外滩", "豫园", "上海博物馆"]}
    calls = _fake_generate(agent, placed=[])
    # 用户在清单上的确认行序恰与心愿序相反
    picked = ["上海博物馆", "外滩", "豫园"]

    asyncio.run(agent._confirm_preplan(session, picked, [], []))

    assert calls, "generation must run"
    # 旧口径：["外滩", "豫园", "上海博物馆"]（心愿尾插序）
    assert calls[0][0] == ["上海博物馆", "外滩", "豫园"]
    assert session.confirmed_sites == picked


def test_named_and_manual_stay_ahead_of_confirmed_order():
    """点名/手工点选仍是最高档：确认序重排不把手填点压到后面。"""
    agent = _agent()
    session = _session()
    _open(agent, session)
    session.pending_site_wishes = {"上海": ["外滩", "豫园", "上海博物馆"]}
    calls = _fake_generate(agent, placed=[])
    picked = ["上海博物馆", "外滩", "豫园"]

    asyncio.run(
        agent._confirm_preplan(
            session, picked, [], [], opt_in=["田子坊"], added=["城隍庙"]
        )
    )

    assert calls, "generation must run"
    # 点名（田子坊）> 手工点选（城隍庙）> 确认序其余（上海博物馆/外滩/豫园）
    assert calls[0][0] == ["田子坊", "城隍庙", "上海博物馆", "外滩", "豫园"]


def test_order_helper_confirmed_wins_over_absorb_order():
    """吸收行内部按确认序排，非吸收行保原序在前；无确认序时零漂移。"""
    from app.services.agent.plan import PlanningAgent

    order = PlanningAgent._order_musts_by_confirmed
    musts = ["手填点", "外滩", "豫园", "上海博物馆", "未确认心愿"]
    absorbed = ["外滩", "豫园", "上海博物馆", "未确认心愿"]
    confirmed = ["上海博物馆", "外滩", "豫园"]
    assert order(musts, confirmed, absorbed) == [
        "手填点",
        "上海博物馆",
        "外滩",
        "豫园",
        "未确认心愿",
    ]
    # 无确认序（start 缝）/ 无吸收标记：原序不变
    assert order(musts, [], absorbed) == musts
    assert order(musts, confirmed, []) == musts


def test_absorb_wishlist_restores_confirmed_order():
    """it-b9f4df987f5c 主通道：_generate_v0 的吸收尾插（心愿建行倒序）
    不得把确认序靠前的吸收行压到尾部——集合不变、只重排。"""
    import asyncio as _asyncio

    from test_plan_agent import _wishlist_agent

    # 建行序：上海博物馆 → 豫园 → 外滩；list_groups 心愿倒序 = 外滩/豫园/上海博物馆
    agent = _wishlist_agent(
        [("上海博物馆", "上海"), ("豫园", "上海"), ("外滩", "上海")]
    )
    from app.services.agent.plan import PlanSession

    session = PlanSession(
        session_id="s-absorb-order",
        device_id="d1",
        cities=["上海"],
        days=2,
        must_visits=["田子坊"],
        confirmed_sites=["上海博物馆", "外滩", "豫园"],
    )
    _asyncio.run(agent._absorb_wishlist(session))
    # 非吸收行（田子坊）保头；吸收行按确认序 上海博物馆 > 外滩 > 豫园
    assert session.must_visits == ["田子坊", "上海博物馆", "外滩", "豫园"]


def test_preselected_non_wish_stays_out_of_musts():
    """集合不变：非心愿的默认预选确认点仍只进 confirmed_sites（想去档），
    不因确认序重排被升进必去行序。"""
    agent = _agent()
    session = _session()
    _open(agent, session)
    session.pending_site_wishes = {"上海": ["豫园"]}
    calls = _fake_generate(agent, placed=[])

    asyncio.run(agent._confirm_preplan(session, ["外滩", "豫园"], [], []))

    assert calls, "generation must run"
    assert calls[0][0] == ["豫园"]
    assert session.confirmed_sites == ["外滩", "豫园"]
