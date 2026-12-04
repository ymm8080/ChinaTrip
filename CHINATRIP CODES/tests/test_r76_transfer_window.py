# -*- coding: utf-8 -*-
"""R76：进城腿班次窗按当日内容类级决策（2026-12-01）。

R57i 挂账「首答即傍晚」治本第一步：生成端 _build_transfers 出腿时按
「到达城当日有游玩内容 → 上午班；仅出发城有内容 → 午后窗 (12:00,21:00)；
两城皆无 → 上午班」类级判定；GET 读闸守卫对齐同一谓词（到达城当日有
内容就保留上午桩），根除「傍晚化挪非钉内容出当日」的跨城挪天
（R72fp 类1）。出腿时决定=先验形状，溢出走排程链 untimed+警告诚实
降级，不做事后挪卡。
"""

from __future__ import annotations

import asyncio
from datetime import time

from app.api.plan import _heal_intercity_evening_stubs
from app.services.agent.plan import (
    PlanningAgent,
    PlanSession,
    _arrival_leg_window,
    _city_day_has_content,
)
from app.services.flights import MockFlightService
from app.services.itinerary import TransferItem, VisitItem
from app.services.itinerary.models import DayPlan, ItineraryPlan
from app.services.trains import MockTrainService


class _NoLLM:
    async def chat(self, messages, *, temperature=0.3, max_tokens=None):
        raise AssertionError("transfer paths must not call the LLM")


class EmptyTrains(MockTrainService):
    """任何城市对都无火车 → 航班链独立验证（mock 09:00/17:00 双班）。"""

    async def search(self, from_city, to_city, date):
        return []


def _agent() -> PlanningAgent:
    return PlanningAgent(
        _NoLLM(), train_service=EmptyTrains(), flight_service=MockFlightService()
    )


def _v(item_id, day, city, *, cat=None, start=None):
    return VisitItem(
        item_id=item_id,
        name=f"点 {item_id}",
        day=day,
        city=city,
        category=cat,
        start_time=start,
        end_time=start,
        duration_minutes=60 if start else None,
    )


def _build(agent, visits, cities, days=4, starts=None, mode="flight"):
    transfers, _ass = asyncio.run(
        agent._build_transfers(
            cities,
            days,
            {},
            dest_starts=starts,
            visits=visits,
            intercity_mode=mode,
        )
    )
    return transfers


def _leg_of_day(transfers, day_no):
    return next((t for t in transfers if t.day == day_no), None)


# ------------------------------------------------------------ 生成端出窗


def test_qucheng_morning_when_dest_has_content():
    """到达城当日有游玩内容 → 上午班（既有口径钉住，整天归到达城）。"""
    go = _leg_of_day(_build(_agent(), [_v("v1", 1, "成都")], ["上海", "成都"]), 1)
    assert go is not None
    assert go.start_time == time(9, 0)
    assert go.flight_no == "MU1001"


def test_qucheng_evening_when_only_origin_has_content():
    """仅出发城当日有内容 → 午后窗，mock 取 17:00 傍晚班（首答即正确）。"""
    go = _leg_of_day(_build(_agent(), [_v("v1", 1, "上海")], ["上海", "成都"]), 1)
    assert go is not None
    assert go.start_time == time(17, 0)
    assert go.end_time == time(20, 0)
    assert go.flight_no == "MU1002"


def test_qucheng_morning_when_neither_city_has_content():
    """两城当日皆无内容 → 上午班（默认整天归到达城）。"""
    go = _leg_of_day(_build(_agent(), [], ["上海", "成都"]), 1)
    assert go is not None
    assert go.start_time == time(9, 0)


def test_hotel_card_alone_is_not_content():
    """到达城当日只有酒店卡（夜卡恒在场）不算内容 → 上午班照常。"""
    go = _leg_of_day(
        _build(_agent(), [_v("n1", 1, "成都", cat="hotel")], ["上海", "成都"]), 1
    )
    assert go is not None
    assert go.start_time == time(9, 0)


def test_hop_leg_follows_same_rule():
    """hop 进城腿同口径：到达城当日有内容→上午班；出发城有→傍晚班。"""
    agent = _agent()
    # 西安 day3 有内容 → 西安→北京 day3 傍晚班
    transfers = _build(
        agent, [_v("vx", 3, "西安")], ["上海", "西安", "北京"], starts=[1, 3]
    )
    d1 = _leg_of_day(transfers, 1)
    d3 = _leg_of_day(transfers, 3)
    assert d1 is not None and d1.start_time == time(9, 0)  # day1 两城皆无内容
    assert d3 is not None and d3.start_time == time(17, 0)
    # 北京 day3 有内容 → 上午班
    transfers2 = _build(
        _agent(), [_v("vb", 3, "北京")], ["上海", "西安", "北京"], starts=[1, 3]
    )
    d3b = _leg_of_day(transfers2, 3)
    assert d3b is not None and d3b.start_time == time(9, 0)


def test_return_windows_unchanged():
    """返程腿窗不进本判定：早回上午窗 (7,12)、末日傍晚窗 (15,21) 原样。"""
    early = _leg_of_day(
        _build(_agent(), [], ["上海", "成都", "上海"], starts=[1, 3]), 3
    )
    assert early is not None
    assert early.start_time == time(9, 0)  # 窗 (7,12) 内 mock 最早=09:00
    final = _leg_of_day(
        _build(_agent(), [], ["上海", "成都", "上海"], starts=[1, 4]), 4
    )
    assert final is not None
    assert final.start_time == time(17, 0)  # 窗 (15,21) 内 mock 最早=17:00


# ------------------------------------------------------------ 共用谓词


def test_city_day_has_content_skips_hotel_structural_and_other_city():
    items = [
        _v("leg-bridge-d2-1", 2, "成都"),
        _v("v1", 2, "成都"),
        _v("h1", 2, "成都", cat="hotel"),
        _v("v9", 2, "上海"),
    ]
    assert _city_day_has_content(items, 2, "成都") is True
    assert _city_day_has_content([items[0], items[2], items[3]], 2, "成都") is False
    assert _city_day_has_content([], 2, "成都") is False


def test_city_day_has_content_skips_transfer_items():
    xfer = TransferItem(
        item_id="t1",
        day=2,
        seq=1,
        from_city="上海",
        to_city="成都",
        mode="flight",
        start_time=time(9, 0),
        end_time=time(12, 0),
    )
    assert _city_day_has_content([xfer], 2, "成都") is False


def test_arrival_leg_window_direct():
    assert _arrival_leg_window([_v("v", 2, "成都")], 2, "上海", "成都") == (
        9,
        None,
    )
    assert _arrival_leg_window([_v("v", 2, "上海")], 2, "上海", "成都") == (
        17,
        (time(12, 0), time(21, 0)),
    )
    assert _arrival_leg_window(None, 2, "上海", "成都") == (9, None)


# ------------------------------------------------------ 读闸守卫对齐


def _heal_session(dest_day2_items):
    session = PlanSession(
        session_id="r76-heal",
        device_id="dev-r76",
        cities=["上海", "成都"],
        days=4,
        state="ready",
        start_date="2026-11-30",
    )
    xfer = TransferItem(
        item_id="t89",
        day=2,
        seq=1,
        from_city="上海",
        to_city="成都",
        mode="flight",
        start_time=time(9, 0),
        end_time=time(12, 0),
        duration_minutes=180,
        flight_no="MU1001",
    )
    session.plan = ItineraryPlan(
        itinerary_id="it-r76",
        cities=["上海", "成都"],
        days=[
            DayPlan(day=1, base_city="上海", items=[_v("v1", 1, "上海")]),
            DayPlan(
                day=2,
                base_city="上海",
                items=[xfer, _v("v2", 2, "上海"), *dest_day2_items],
            ),
            DayPlan(day=3, base_city="成都", items=[_v("v3", 3, "成都")]),
            DayPlan(day=4, base_city="成都", items=[_v("v4", 4, "成都")]),
        ],
        assumptions=[],
    )
    return session


def _xfer_of(session):
    return next(
        i for d in session.plan.days for i in d.items if isinstance(i, TransferItem)
    )


def test_heal_keeps_morning_when_dest_day_has_content():
    """到达城当日有非钉游玩内容 → 保留上午桩（不再挪内容出当日）。"""
    agent = _agent()
    session = _heal_session([_v("vd", 2, "成都")])
    notes = asyncio.run(_heal_intercity_evening_stubs(session, agent))
    assert notes == []
    xfer = _xfer_of(session)
    assert xfer.start_time == time(9, 0)
    assert xfer.flight_no == "MU1001"
    assert any("已有游玩安排" in str(a) for a in session.plan.assumptions)
    # 幂等：重跑不重复留痕、不再动作
    notes2 = asyncio.run(_heal_intercity_evening_stubs(session, agent))
    assert notes2 == []
    assert len([a for a in session.plan.assumptions if "已有游玩安排" in str(a)]) == 1


def test_heal_still_fires_when_dest_day_has_only_hotel_card():
    """到达城当日只有酒店卡=不算内容 → 傍晚化照常（R57 口径保住）。"""
    agent = _agent()
    session = _heal_session([_v("hn", 2, "成都", cat="hotel")])
    asyncio.run(_heal_intercity_evening_stubs(session, agent))
    xfer = _xfer_of(session)
    assert xfer.start_time == time(17, 0)
    assert xfer.flight_no == "MU1002"
