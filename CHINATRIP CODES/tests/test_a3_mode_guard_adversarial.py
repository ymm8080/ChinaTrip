# -*- coding: utf-8 -*-
"""A-3（2026-12-03）transfers/mode 守卫对抗测试集。

逐条针对 63ed61b4 决策表的边界，重点补「改乘→重排→改乘→再重排」漂移链：
用户显式改乘的结果在反复改乘与 GET 读闸自愈后不得被系统翻回。

现行行为（本测试锁定的口径）：
  ① 用户手动改乘走午后窗 12:00-21:00；窗内无班回退全天最早班，不阻塞；
  ② 新到达「压住」当日目的地钉住景点开始（pin.start < arrival）时改选
     最早上午班——注意不是「到达早于钉住」，而是到达晚于/压住钉住；
  ③ 上午班仍压住钉住则照选并披露「未能避开」；
  ④ GET 读闸只认 MU1001 09:00 旧桩，已显式改乘的腿（MU1002）不回头；
  ⑤ train↔flight 两向都走同一守卫与回填尾。
"""

from __future__ import annotations

import asyncio
from datetime import time

from app.api.plan import _heal_intercity_evening_stubs
from app.services.agent.plan import PlanningAgent, PlanSession
from app.services.flights import MockFlightService
from app.services.itinerary import VisitItem
from app.services.itinerary.models import DayPlan, ItineraryPlan, TransferItem
from app.services.trains import MockTrainService


class _NoLLM:
    async def chat(self, messages, *, temperature=0.3, max_tokens=None):
        raise AssertionError("mode switch must not call the LLM")


def _agent() -> PlanningAgent:
    return PlanningAgent(
        _NoLLM(), train_service=MockTrainService(), flight_service=MockFlightService()
    )


def _visit(item_id, day, city, name, start, minutes, pinned=False):
    end = None
    if start is not None:
        base = start.hour * 60 + start.minute + minutes
        end = time(base // 60 % 24, base % 60)
    return VisitItem(
        item_id=item_id,
        name=name,
        day=day,
        city=city,
        start_time=start,
        end_time=end,
        duration_minutes=minutes,
        pinned=pinned,
    )


def _session(pin_at, *, mode="flight", cities=("上海", "成都")):
    origin, dest = cities
    session = PlanSession(
        session_id="a3-mode-guard",
        device_id="dev-a3",
        cities=list(cities),
        days=3,
        state="ready",
        start_date="2026-12-03",
    )
    xfer = TransferItem(
        item_id="t89",
        day=2,
        seq=1,
        from_city=origin,
        to_city=dest,
        mode=mode,
        start_time=time(9, 0),
        end_time=time(12, 0),
        duration_minutes=180,
        flight_no="MU1001" if mode == "flight" else None,
        train_no=None if mode == "flight" else "G7351",
    )
    pin = _visit("v-pin", 2, dest, "钉住景点", pin_at, 90, pinned=True)
    session.plan = ItineraryPlan(
        itinerary_id="it-a3",
        cities=list(cities),
        days=[
            DayPlan(
                day=1,
                base_city=origin,
                items=[_visit("v1", 1, origin, "上午点", time(9, 0), 120, pinned=True)],
            ),
            DayPlan(day=2, base_city=origin, items=[xfer, pin]),
            DayPlan(
                day=3,
                base_city=dest,
                items=[_visit("v3", 3, dest, "末日点", time(9, 0), 180)],
            ),
        ],
        assumptions=[],
    )
    return session


def _xfer(session, item_id="t89"):
    return next(
        i
        for d in session.plan.days
        for i in d.items
        if getattr(i, "item_id", "") == item_id
    )


# ---- ① 政策窗无班回退全天最早班，不阻塞（对抗：用只有 09:00 的 service） ----


def test_policy_window_empty_falls_back_to_earliest_without_raising():
    """preferred_window(12-21) 无任何班 → 回退全天最早 09:00，不抛 no_flight_found。"""

    class _MorningOnly:
        async def search(self, from_city, to_city, date):
            from app.services.flights import FlightOption

            return [FlightOption("MU1001", time(9, 0), time(12, 0), 180)]

    agent = _agent()
    agent._flights = _MorningOnly()
    session = _session(pin_at=time(21, 0))  # 钉住不冲突
    _report, _summary, notes = asyncio.run(
        agent.switch_transfer_mode(session, "t89", mode="flight")
    )
    xfer = _xfer(session)
    assert xfer.start_time == time(9, 0) and xfer.flight_no == "MU1001"
    assert not any("未能避开" in str(n) for n in notes)


# ---- ② 漂移链：改乘→(GET)重排→改乘→(GET)重排，钉住不漂 ----


def test_drift_chain_no_pin_conflict_idempotent():
    """无冲突：改乘→读闸→改乘→读闸，始终是 MU1002 17:00，不被翻回早班。"""
    agent = _agent()
    session = _session(pin_at=time(21, 0))
    for _round in range(2):
        asyncio.run(agent.switch_transfer_mode(session, "t89", mode="flight"))
        xfer = _xfer(session)
        assert xfer.flight_no == "MU1002" and xfer.start_time == time(17, 0)
        asyncio.run(_heal_intercity_evening_stubs(session, agent))
        xfer = _xfer(session)
        # GET 读闸只认 MU1001 09:00 旧桩，MU1002 不回头。
        assert xfer.flight_no == "MU1002" and xfer.start_time == time(17, 0)
    pin = next(i for i in session.plan.days[1].items if i.item_id == "v-pin")
    assert pin.start_time == time(21, 0) and pin.pinned


def test_drift_chain_pin_conflict_stays_morning():
    """钉住冲突：改乘→读闸→改乘→读闸，始终回 MU1001 09:00，钉住卡不动。"""
    agent = _agent()
    session = _session(pin_at=time(14, 0))
    for _round in range(2):
        _report, _summary, notes = asyncio.run(
            agent.switch_transfer_mode(session, "t89", mode="flight")
        )
        xfer = _xfer(session)
        assert xfer.flight_no == "MU1001" and xfer.start_time == time(9, 0)
        assert any("改选最早上午班" in str(n) for n in notes)
        asyncio.run(_heal_intercity_evening_stubs(session, agent))
        xfer = _xfer(session)
        assert xfer.start_time == time(9, 0)  # 上午桩不被读闸再翻
    pin = next(i for i in session.plan.days[1].items if i.item_id == "v-pin")
    assert pin.start_time == time(14, 0) and pin.pinned


def test_explicit_evening_choice_not_overturned_by_read_gate():
    """用户显式选 17:00（钉住 21:00 不冲突）→ GET 读闸不得回改上午班。"""
    agent = _agent()
    session = _session(pin_at=time(21, 0))
    asyncio.run(agent.switch_transfer_mode(session, "t89", mode="flight"))
    assert _xfer(session).flight_no == "MU1002"
    notes = asyncio.run(_heal_intercity_evening_stubs(session, agent))
    assert _xfer(session).flight_no == "MU1002"
    assert not any("改回最早上午班" in str(n) for n in notes)


# ---- ③ 披露边界：上午班仍压住钉住 ----


def test_morning_still_conflicting_discloses_and_keeps_evening():
    """钉住 08:00 早于任何到达 → 照选 17:00 并披露「未能避开」。"""
    agent = _agent()
    session = _session(pin_at=time(8, 0))
    _report, _summary, notes = asyncio.run(
        agent.switch_transfer_mode(session, "t89", mode="flight")
    )
    assert _xfer(session).start_time == time(17, 0)
    assert any("未能避开" in str(n) for n in notes)


def test_pin_at_exact_arrival_is_conflict():
    """边界：钉住开始 == 傍晚到达 20:00 → pin.start < arrival 为 False，不冲突。"""
    agent = _agent()
    session = _session(pin_at=time(20, 0))
    _report, _summary, notes = asyncio.run(
        agent.switch_transfer_mode(session, "t89", mode="flight")
    )
    assert _xfer(session).flight_no == "MU1002"
    assert not any("钉住" in str(n) for n in notes)


# ---- ⑤ train↔flight 两向 ----


def test_flight_to_train_and_back_both_keep_guard():
    """flight→train→flight 三轮改乘，钉住冲突守卫每轮都生效。"""
    agent = _agent()
    session = _session(pin_at=time(14, 0), mode="flight", cities=("上海", "杭州"))
    # 上海→杭州无航班（mock 航班任意城市两档都有）；先飞后铁再飞。
    asyncio.run(agent.switch_transfer_mode(session, "t89", mode="flight"))
    assert _xfer(session).flight_no == "MU1001"  # 钉住冲突回早班
    asyncio.run(agent.switch_transfer_mode(session, "t89", mode="train"))
    xfer = _xfer(session)
    # G7503 12:10→13:14 到达早于钉住 14:00，不冲突，午后窗保留。
    assert xfer.mode == "train" and xfer.train_no == "G7503"
    asyncio.run(agent.switch_transfer_mode(session, "t89", mode="flight"))
    assert _xfer(session).flight_no == "MU1001"


def test_train_mode_conflict_discloses_when_real_morning_before_window_floor():
    """train 午班压住钉住、真实早班早于 08:00 窗底 → 照选并披露（口径缺口锁定）。

    成都→重庆：午后窗 G8511 12:20→14:05 压住钉住 14:00；回退窗 08:00-12:00
    按 dep_time 取早班，但 G8501 07:30 早于窗底 08:00 被排除 → alt=None →
    「未能避开」。这是现行口径（高铁早班常早于 08:00）——决策表 A-3 第②行
    已列为待复核项；本测试锁定现状，口径若改（放宽窗底到 06:00）需同步改断言。
    """
    agent = _agent()
    session = _session(pin_at=time(14, 0), mode="train", cities=("成都", "重庆"))
    _report, _summary, notes = asyncio.run(
        agent.switch_transfer_mode(session, "t89", mode="train")
    )
    xfer = _xfer(session)
    assert xfer.train_no == "G8511", (xfer.train_no, notes)
    assert any("未能避开" in str(n) for n in notes)
