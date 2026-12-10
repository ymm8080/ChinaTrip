# -*- coding: utf-8 -*-
"""R92（2026-12-10 用户实录 it-7f0a52bb129c）：城际腿拖到前一天改城后
必须归位 + 定向补点（含未排必去真实落卡）。

事故形态：9 天北京/西安/上海行程，用户把 xfer-d7（西安→上海 09:00-12:00）
从 day7 拖到 day6 → day6 基准城被重算为上海，但旧链路只改 base_city：
① 西安四张灰卡（无时刻）因「出发城骨架豁免」永久焊在上海天；
② day6 下午 / day7 整天空着，unplaced 池里的上海候选（含必去）无人捞。

本文件钉死修复口径：
1. 归位闸收紧（_enforce_city_coherence）：「卡在外城天 + 无时刻 + 当天
   对该城容量不足」三件齐才归位；已排时卡与本城天一律不动（幂等稳定）。
2. 腿换天改城（_resync_day_base_cities 返回改城天列表）→ 改城日外城
   灰卡归位（必去可挪不可删）→ 兜底重排 → 改城天 + 腿源天定向补点
   （refill_days + include_musts：必去真实落卡带时刻、从想去消名；
   几何/营业/时长闸照常，迪士尼 241min 超大件与 1km 同址件按既有闸留池）。
3. 无改城的拖拽（同天重排）不触发任何补点。
"""

from __future__ import annotations

import asyncio
from datetime import time

from app.services.agent.plan import (
    PlanningAgent,
    PlanSession,
    _enforce_city_coherence,
    _resync_day_base_cities,
)
from app.services.flights import FlightOption, MockFlightService
from app.services.itinerary import TransferItem, VisitItem
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    UnplacedCandidate,
)
from app.services.trains import MockTrainService

# 上海各点坐标（真实相对位置：外滩↔东方明珠 ~1.5km，武康路在城西、
# 距外滩 ~3km——聚族补点闸 _CLUSTER_FILL_KM=5km 之内）
SH_BUND = GeoPoint(lon=121.4900, lat=31.2400)
SH_ORIENTAL = GeoPoint(lon=121.5050, lat=31.2397)  # 距外滩 ~1.4km（>1km 同址闸）
SH_WUKANG = GeoPoint(lon=121.4650, lat=31.2250)


class _NoLLM:
    async def chat(self, messages, *, temperature=0.3, max_tokens=None):
        raise AssertionError("R92 paths must not call the LLM")


class EmptyTrains(MockTrainService):
    async def search(self, from_city, to_city, date):
        return []


def _agent() -> PlanningAgent:
    return PlanningAgent(
        _NoLLM(), train_service=EmptyTrains(), flight_service=MockFlightService()
    )


def _visit(
    item_id: str,
    day: int,
    city: str,
    *,
    start: time | None = None,
    dur: int = 60,
    must: bool = False,
    location: GeoPoint | None = None,
) -> VisitItem:
    end = time(start.hour + 1, start.minute) if start is not None else None
    return VisitItem(
        item_id=item_id,
        name=f"点{item_id}",
        day=day,
        city=city,
        duration_minutes=dur,
        start_time=start,
        end_time=end,
        must=must,
        location=location,
    )


def _xfer(item_id: str, day: int, frm: str, to: str) -> TransferItem:
    return TransferItem(
        item_id=item_id,
        day=day,
        seq=1,
        from_city=frm,
        to_city=to,
        mode="flight",
        start_time=time(9, 0),
        end_time=time(12, 0),
        duration_minutes=180,
        flight_no="MU1001",
    )


def _stub_session() -> PlanSession:
    """北京×3/西安×3/上海×3；xfer-d7（西安→上海 09:00）原在 day7，
    day6 躺着 4 张无时刻西安卡（含 1 张必去）——用户实录同款盘面。"""
    session = PlanSession(
        session_id="r92-drag",
        device_id="dev-r92",
        cities=["北京", "西安", "上海"],
        days=9,
        state="ready",
        start_date="2026-12-14",
        must_visits=["华清宫", "外滩"],
    )
    xfer_d4 = _xfer("xfer-d4", 4, "北京", "西安")
    xfer_d7 = _xfer("xfer-d7", 7, "西安", "上海")
    plan = ItineraryPlan(
        itinerary_id="it-r92",
        cities=["北京", "西安", "上海"],
        days=[
            DayPlan(
                day=1,
                base_city="北京",
                items=[_visit("b1", 1, "北京", start=time(9, 0))],
            ),
            DayPlan(
                day=2,
                base_city="北京",
                items=[_visit("b2", 2, "北京", start=time(9, 0))],
            ),
            DayPlan(
                day=3,
                base_city="北京",
                items=[_visit("b3", 3, "北京", start=time(9, 0))],
            ),
            DayPlan(
                day=4,
                base_city="西安",
                items=[xfer_d4, _visit("x41", 4, "西安", start=time(14, 0))],
            ),
            DayPlan(
                day=5,
                base_city="西安",
                items=[_visit("x51", 5, "西安", start=time(9, 0), dur=120)],
            ),
            DayPlan(
                day=6,
                base_city="西安",
                items=[
                    _visit("v19", 6, "西安", dur=60, must=True),  # 华清宫（必去灰卡）
                    _visit("v20", 6, "西安", dur=60),
                    _visit("v21", 6, "西安", dur=60),
                    _visit("v22", 6, "西安", dur=60),
                ],
            ),
            DayPlan(
                day=7,
                base_city="上海",
                items=[
                    xfer_d7,
                    _visit(
                        "v30",
                        7,
                        "上海",
                        start=time(15, 30),
                        dur=120,
                        location=SH_ORIENTAL,
                    ),
                ],
            ),
            DayPlan(
                day=8,
                base_city="上海",
                items=[_visit("s81", 8, "上海", start=time(9, 0))],
            ),
            DayPlan(
                day=9,
                base_city="上海",
                items=[_visit("s91", 9, "上海", start=time(9, 0))],
            ),
        ],
        unplaced=[
            UnplacedCandidate(
                name="外滩",
                poi_id="ct_上海_2",
                category="attraction",
                city="上海",
                duration_minutes=60,
                location=SH_BUND,
                must=True,
                reason="must_unseated",
            ),
            UnplacedCandidate(
                name="武康路",
                poi_id="ct_上海_41",
                category="attraction",
                city="上海",
                duration_minutes=90,
                location=SH_WUKANG,
                reason="当日容量不足，武康路排不下",
            ),
        ],
        assumptions=["有 10 个想去的点当天排不下，已列入「想去」并附原因。"],
    )
    session.plan = plan
    return session


def _day(plan: ItineraryPlan, day_no: int) -> DayPlan:
    return next(d for d in plan.days if d.day == day_no)


def _sight_names(day: DayPlan) -> set[str]:
    return {
        i.name
        for i in day.items
        if isinstance(i, VisitItem) and (i.category or "") not in ("food", "hotel")
    }


# ---------------------------------------------------------------- 核心写径


def test_drag_transfer_to_earlier_day_rehomes_and_refills():
    agent = _agent()
    session = _stub_session()
    _, _, notes = asyncio.run(
        agent.move_item(session, "xfer-d7", new_day=6, after_item_id=None)
    )
    plan = session.plan
    assert plan is not None

    # ① 腿确实落在 day6，改城披露在案
    xfer = next(
        i
        for d in plan.days
        for i in d.items
        if isinstance(i, TransferItem) and i.item_id == "xfer-d7"
    )
    assert xfer.day == 6
    assert _day(plan, 6).base_city == "上海"
    assert any("上海" in str(n) for n in notes)

    # ② 改城日不再残留任何西安卡（归位：必去可挪不可删）
    day6 = _day(plan, 6)
    for it in day6.items:
        if isinstance(it, VisitItem) and (it.category or "") not in ("food", "hotel"):
            assert it.city != "西安", f"西安卡仍焊在 day6: {it.name}"
    homed = [
        i
        for d in plan.days
        for i in d.items
        if isinstance(i, VisitItem) and i.name in {"点v19", "点v20", "点v21", "点v22"}
    ]
    assert {i.day for i in homed} <= {4, 5}
    # 必去灰卡归位后仍带 must 标（没有静默丢、没有降级成普通卡）
    huaqing = next(i for i in homed if i.name == "点v19")
    assert huaqing.must is True
    # 归位有披露
    assert any(
        "改排" in str(n) or "归位" in str(n) or "已从第6天" in str(n) for n in notes
    )

    # ③ 上海必去真实落卡：带时刻、must 标、从 unplaced 消名
    day6_names = _sight_names(day6)
    placed_must = next(
        (
            i
            for d in plan.days
            for i in d.items
            if isinstance(i, VisitItem) and i.name == "外滩"
        ),
        None,
    )
    assert placed_must is not None, "必去「外滩」没有被补进改城天"
    assert placed_must.day in (6, 7)
    assert placed_must.start_time is not None
    assert placed_must.must is True
    assert all(u.name != "外滩" for u in plan.unplaced)
    assert any("必去" in str(n) and "外滩" in str(n) for n in notes)

    # ④ 非必去上海填充件也进改城天/腿源天（用户实录「insert more shanghai site」）
    assert "武康路" in (day6_names | _sight_names(_day(plan, 7)))

    # ⑤ 补点只进改城天+腿源天：day8/9 不被扰动
    assert _sight_names(_day(plan, 8)) == {"点s81"}
    assert _sight_names(_day(plan, 9)) == {"点s91"}


# ---------------------------------------------------- 分割日语义（用户纠正）


class _MidDayFlights(MockFlightService):
    """14:00-17:00 班次：腿前给出发城留上午窗、腿后给到达城留晚上窗。"""

    async def search(self, from_city, to_city, date):
        if from_city == to_city:
            return []
        return [FlightOption("MU1003", time(14, 0), time(17, 0), 180)]


def _midday_session() -> PlanSession:
    """用户 2026-12-10 纠正的准确语义：拖 14:00 的腿到 day6 → day6 是
    「上午西安、下午飞、晚上上海」的分割日——不是纯上海天。上午的西安
    卡该留下排进上午窗，晚上的上海候选（必去）该补进腿后窗。"""
    session = PlanSession(
        session_id="r92-midday",
        device_id="dev-r92",
        cities=["北京", "西安", "上海"],
        days=9,
        state="ready",
        start_date="2026-12-14",
        must_visits=["西安城墙", "外滩"],
    )
    xfer_d4 = _xfer("xfer-d4", 4, "北京", "西安")
    xfer_d7 = TransferItem(
        item_id="xfer-d7",
        day=7,
        seq=2,
        from_city="西安",
        to_city="上海",
        mode="flight",
        start_time=time(14, 0),
        end_time=time(17, 0),
        duration_minutes=180,
        flight_no="MU1003",
    )
    plan = ItineraryPlan(
        itinerary_id="it-r92-midday",
        cities=["北京", "西安", "上海"],
        days=[
            DayPlan(
                day=1,
                base_city="北京",
                items=[_visit("b1", 1, "北京", start=time(9, 0))],
            ),
            DayPlan(
                day=2,
                base_city="北京",
                items=[_visit("b2", 2, "北京", start=time(9, 0))],
            ),
            DayPlan(
                day=3,
                base_city="北京",
                items=[_visit("b3", 3, "北京", start=time(9, 0))],
            ),
            DayPlan(
                day=4,
                base_city="西安",
                items=[xfer_d4, _visit("x41", 4, "西安", start=time(14, 0))],
            ),
            DayPlan(
                day=5,
                base_city="西安",
                items=[_visit("x51", 5, "西安", start=time(9, 0), dur=120)],
            ),
            DayPlan(
                day=6,
                base_city="西安",
                items=[
                    _visit("w1", 6, "西安", dur=60, must=True),  # 西安城墙（必去灰卡）
                    _visit("w2", 6, "西安", dur=60),
                ],
            ),
            DayPlan(
                day=7,
                base_city="上海",
                items=[
                    xfer_d7,
                    _visit(
                        "v30",
                        7,
                        "上海",
                        start=time(18, 0),
                        dur=60,
                        location=SH_ORIENTAL,
                    ),
                ],
            ),
            DayPlan(
                day=8,
                base_city="上海",
                items=[_visit("s81", 8, "上海", start=time(9, 0))],
            ),
            DayPlan(
                day=9,
                base_city="上海",
                items=[_visit("s91", 9, "上海", start=time(9, 0))],
            ),
        ],
        unplaced=[
            UnplacedCandidate(
                name="外滩",
                poi_id="ct_上海_2",
                category="attraction",
                city="上海",
                duration_minutes=60,
                location=SH_BUND,
                must=True,
                reason="must_unseated",
                best_visit_time="evening",
            ),
        ],
        assumptions=[],
    )
    session.plan = plan
    return session


def test_drag_midday_leg_keeps_morning_sites_and_fills_evening():
    """分割日：腿（14:00 西安→上海）拖到 day6 后——
    ① 西安上午卡留在 day6 并排进腿前窗（出发缓冲 90 分钟前收尾）；
    ② 必去「外滩」（evening）补进腿后窗（落地缓冲 150 分钟后）；
    ③ day7 空出的空间也重排（腿已不在，全天上海）。"""
    agent = PlanningAgent(
        _NoLLM(), train_service=EmptyTrains(), flight_service=_MidDayFlights()
    )
    session = _midday_session()
    _, _, notes = asyncio.run(
        agent.move_item(session, "xfer-d7", new_day=6, after_item_id=None)
    )
    plan = session.plan
    assert plan is not None
    day6 = _day(plan, 6)

    # 腿确实在 day6，14:00 时刻表班次原样
    xfer = next(i for i in day6.items if isinstance(i, TransferItem))
    assert xfer.start_time == time(14, 0)
    assert xfer.end_time == time(17, 0)

    # ① 西安上午卡没有被归位闸赶走（腿前容量 420 ≥ 60），且排进腿前
    w1 = next(
        (i for i in day6.items if isinstance(i, VisitItem) and i.name == "点w1"),
        None,
    )
    w2 = next(
        (i for i in day6.items if isinstance(i, VisitItem) and i.name == "点w2"),
        None,
    )
    assert w1 is not None and w2 is not None, "上午有容量的西安卡不该被归位"
    assert w1.start_time is not None and w2.start_time is not None
    for w in (w1, w2):
        assert (w.end_time.hour * 60 + w.end_time.minute) <= 14 * 60 - 90, (
            f"西安卡必须收在出发缓冲前: {w.name} {w.start_time}-{w.end_time}"
        )
    assert w1.must is True

    # ② 必去「外滩」补进腿后晚上窗
    bund = next(
        (
            i
            for d in plan.days
            for i in d.items
            if isinstance(i, VisitItem) and i.name == "外滩"
        ),
        None,
    )
    assert bund is not None, "腿后晚上窗空着，必去「外滩」必须被补进"
    assert bund.day == 6
    assert bund.start_time is not None
    assert (bund.start_time.hour * 60 + bund.start_time.minute) >= 17 * 60 + 150, (
        f"外滩必须落在落地缓冲后: {bund.start_time}"
    )
    assert bund.must is True
    assert all(u.name != "外滩" for u in plan.unplaced)
    assert any("必去" in str(n) and "外滩" in str(n) for n in notes)


def test_drag_without_city_shift_triggers_no_refill():
    """同天重排（src==new_day）：不改城 → 不归位、不补点、池不动。"""
    agent = _agent()
    session = _stub_session()
    pool_before = list(session.plan.unplaced)
    _, _, notes = asyncio.run(
        agent.move_item(session, "xfer-d7", new_day=7, after_item_id=None)
    )
    plan = session.plan
    assert plan is not None
    # 同天挪到日首：base_city 全不变 → 无归位/补点披露
    assert [d.base_city for d in plan.days] == [
        "北京",
        "北京",
        "北京",
        "西安",
        "西安",
        "西安",
        "上海",
        "上海",
        "上海",
    ]
    assert list(plan.unplaced) == pool_before
    assert not any("改城" in str(n) or "必去" in str(n) for n in notes)


# ------------------------------------------------------------ 归位闸单元面


def _shift_plate() -> ItineraryPlan:
    """day2=上海（改城后），17:00 上海→成都腿使成都当天容量 0（落地缓冲后
    无日终剩余）；一张无时刻成都灰卡 + 一张已排时成都卡 + 一张本城（上海）
    无时刻卡。"""
    xfer = TransferItem(
        item_id="xfer-eve",
        day=2,
        seq=1,
        from_city="上海",
        to_city="成都",
        mode="flight",
        start_time=time(17, 0),
        end_time=time(20, 0),
        duration_minutes=180,
        flight_no="MU1002",
    )
    timed_cd = _visit("t1", 2, "成都", start=time(14, 0), dur=60)
    untimed_cd = _visit("u1", 2, "成都", dur=60)
    untimed_sh = _visit("u2", 2, "上海", dur=60)
    return ItineraryPlan(
        itinerary_id="it-gate",
        cities=["上海", "成都"],
        days=[
            DayPlan(
                day=1,
                base_city="上海",
                items=[_visit("a1", 1, "上海", start=time(9, 0))],
            ),
            DayPlan(
                day=2,
                base_city="上海",
                items=[xfer, timed_cd, untimed_cd, untimed_sh],
            ),
            DayPlan(
                day=3,
                base_city="成都",
                items=[_visit("c1", 3, "成都", start=time(9, 0), dur=120)],
            ),
        ],
        unplaced=[],
        assumptions=[],
    )


def test_coherence_gate_rehomes_only_untimed_foreign_card_without_capacity():
    plan = _shift_plate()
    notes = _enforce_city_coherence(plan)
    day2 = _day(plan, 2)
    names = {i.name for i in day2.items if isinstance(i, VisitItem)}
    # 无时刻外城卡（成都）被归位；已排时成都卡不动；本城无时刻卡不动
    assert "点u1" not in names
    assert "点t1" in names
    assert "点u2" in names
    moved = next(
        i
        for d in plan.days
        for i in d.items
        if isinstance(i, VisitItem) and i.name == "点u1"
    )
    assert moved.day == 3  # 成都 base 天
    assert notes
    assert moved.start_time is not None  # 归位后日末兜底直接排上时刻
    assert _enforce_city_coherence(plan) == []  # 重放零改动（幂等）


def test_resync_returns_changed_days():
    session = _stub_session()
    plan = session.plan
    assert plan is not None
    # 模拟拖拽完成态：xfer-d7 已插到 day6，再重算 from_day=6
    xfer_d7 = next(
        i for d in plan.days for i in d.items if getattr(i, "item_id", "") == "xfer-d7"
    )
    _day(plan, 7).items.remove(xfer_d7)
    _day(plan, 6).items.insert(0, xfer_d7)
    xfer_d7.day = 6
    notes, changed = _resync_day_base_cities(plan, from_day=6)
    assert changed == [6]
    assert _day(plan, 6).base_city == "上海"
    assert _day(plan, 7).base_city == "上海"  # 腿源天原本就是上海，不变
    assert any("上海" in str(n) for n in notes)
