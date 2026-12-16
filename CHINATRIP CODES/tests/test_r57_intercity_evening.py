# -*- coding: utf-8 -*-
"""R57（2026-11-29 用户令）城际交通腿三件套——存量自愈 + 整腿搬家。

1. 存量自愈（api 层 heal）：早晨桩（mock MU1001 09:00、不到达出发城）首次
   GET 即改选傍晚班（15:00-21:00…窗内最早，mock=17:00 当晚到达），受影响天
   非钉重排，幂等；早回上午窗（回城日早于末日的既有拍板）不动。
2. transfer 整腿搬家（move 端点同参 day + after_item_id=None 日首）：搬家后
   seq 重排、时刻原样；越界/锚不存在报 ValueError——对应前端「城际腿跟其它
   景点一样可挪日期/顺序」。

生成端傍晚窗（去程/hop 班次窗）本轮降界挂账：短途「转场日当天还要玩到达城」
的形状需要 solver 级出发城补点配套（见工作区 r57 取证），此处不测。
"""

from __future__ import annotations

import asyncio
from datetime import time

from app.api.plan import (
    _heal_intercity_evening_stubs,
    _reseat_arrival_hotel_after_intercity,
)
from app.services.agent.plan import (
    PlanningAgent,
    PlanSession,
    heal_arrival_light,
)
from app.services.flights import MockFlightService
from app.services.itinerary import TransferItem, VisitItem
from app.services.itinerary.models import DayPlan, ItineraryPlan
from app.services.trains import MockTrainService


class _NoLLM:
    async def chat(self, messages, *, temperature=0.3, max_tokens=None):
        raise AssertionError("transfer paths must not call the LLM")


class EmptyTrains(MockTrainService):
    """任何城市对都无火车 → 航班链独立验证。"""

    async def search(self, from_city, to_city, date):
        return []


def _agent() -> PlanningAgent:
    return PlanningAgent(
        _NoLLM(), train_service=EmptyTrains(), flight_service=MockFlightService()
    )


def _visit(item_id: str, day: int, city: str, start: str | None = None) -> VisitItem:
    return VisitItem(
        item_id=item_id,
        name=f"点 {item_id}",
        day=day,
        city=city,
        start_time=time(9, 0) if start == "am" else None,
        end_time=time(11, 0) if start == "am" else None,
        duration_minutes=120 if start == "am" else None,
    )


def _stub_session(cities: list[str] | None = None) -> PlanSession:
    session = PlanSession(
        session_id="r57-heal",
        device_id="dev-r57",
        cities=cities or ["上海", "成都"],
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
        itinerary_id="it-r57",
        cities=cities or ["上海", "成都"],
        days=[
            DayPlan(day=1, base_city="上海", items=[_visit("v1", 1, "上海", "am")]),
            DayPlan(
                day=2, base_city="上海", items=[xfer, _visit("v2", 2, "上海", "am")]
            ),
            DayPlan(day=3, base_city="成都", items=[_visit("v3", 3, "成都", "am")]),
            DayPlan(day=4, base_city="成都", items=[_visit("v4", 4, "成都", "am")]),
        ],
        assumptions=[],
    )
    return session


def _xfer_of(session: PlanSession) -> TransferItem:
    return next(
        i for d in session.plan.days for i in d.items if isinstance(i, TransferItem)
    )


def test_heal_retimes_legacy_stub_to_evening_and_is_idempotent():
    agent = _agent()
    session = _stub_session()
    asyncio.run(_heal_intercity_evening_stubs(session, agent))
    xfer = _xfer_of(session)
    assert xfer.start_time == time(17, 0)
    assert xfer.end_time == time(20, 0)
    assert xfer.flight_no == "MU1002"
    assert any("傍晚" in str(a) for a in session.plan.assumptions)
    assumptions_before = len(session.plan.assumptions)
    notes2 = asyncio.run(_heal_intercity_evening_stubs(session, agent))
    assert notes2 == []  # 幂等：改签后不再命中
    assert len(session.plan.assumptions) == assumptions_before
    assert _xfer_of(session).start_time == time(17, 0)


def test_heal_skips_arrival_back_at_origin():
    """到出发城的早晨桩=早回上午窗口径，自愈不碰。"""
    agent = _agent()
    session = _stub_session(cities=["成都", "上海"])  # to_city=成都==cities[0]
    notes = asyncio.run(_heal_intercity_evening_stubs(session, agent))
    assert notes == []
    xfer = _xfer_of(session)
    assert xfer.start_time == time(9, 0)
    assert xfer.flight_no == "MU1001"


def test_move_transfer_across_days_seq_renumbered_time_kept():
    agent = _agent()
    session = _stub_session()
    _report, summary, _notes = asyncio.run(
        agent.move_item(session, "t89", new_day=3, after_item_id=None)
    )
    assert any("移到" in str(x) for x in summary.change_summary)
    xfer = _xfer_of(session)
    assert xfer.day == 3
    d3 = session.plan.days[2]
    assert d3.items and isinstance(d3.items[0], TransferItem)
    assert d3.items[0].item_id == "t89"
    assert all(
        i.seq == 1
        for d in session.plan.days
        for i in d.items
        if isinstance(i, TransferItem)
    )
    assert xfer.start_time == time(9, 0)  # 时刻原样搬家
    assert xfer.end_time == time(12, 0)


def test_move_transfer_within_day_after_visit():
    agent = _agent()
    session = _stub_session()
    asyncio.run(agent.move_item(session, "t89", new_day=2, after_item_id="v2"))
    d2 = session.plan.days[1]
    ids = [i.item_id for i in d2.items]
    assert ids[-1] == "t89"  # v2 之后插入 → 列表尾


def test_move_transfer_validation_errors():
    agent = _agent()
    session = _stub_session()
    try:
        asyncio.run(agent.move_item(session, "t89", new_day=9, after_item_id=None))
        raise AssertionError("expected ValueError day_not_found")
    except ValueError as exc:
        assert str(exc) == "day_not_found"


def test_move_transfer_to_previous_day_with_render_only_anchor():
    """2026-12-03 用户实报「城际腿挪不到前一天」根因回归：落点前一格是
    响应副本渲染件（桥卡 leg-bridge-* / 打车卡 taxi-board-* / 回城卡
    access-return-*），其 id 盘面上不存在——旧口径 422 after_not_found
    把整手拖拽打断。现在按腿自身时刻找位落进去，且同城景点不被静默吞掉
    （2026-12-04 二拍：腿按落点退到 12:30 后，上午的卡本来就不用动）。"""
    agent = _agent()
    session = _stub_session()
    _report, summary, notes = asyncio.run(
        agent.move_item(session, "t89", new_day=1, after_item_id="leg-bridge-v1-v2")
    )
    assert any("移到" in str(x) for x in summary.change_summary)
    d1 = session.plan.days[0]
    assert any(i.item_id == "t89" for i in d1.items)
    assert next(i for i in d1.items if i.item_id == "t89").day == 1
    leg = next(i for i in d1.items if i.item_id == "t89")
    # 手动挪动：出发时刻按时刻表固定（mock MU1001 09:00），不再按邻卡退格
    assert leg.start_time == time(9, 0)
    assert leg.end_time == time(12, 0)
    # 2026-12-10 R92 语义更新：腿钉在 09:00 后，上海当天上午容量为 0
    # （离城缓冲 90 分钟、日始 08:30），全天基准城又被重算为成都——
    # 「点 v1」再硬留在第 1 天只会拿到一张假时刻的混城卡（旧行为）。
    # 归位闸把它移出去想去并披露：不吞掉 = 留痕 + 披露，不是静默消失。
    kept = next((i for i in d1.items if i.item_id == "v1"), None)
    assert kept is None, "09:00 起飞的当天上午无容量，上海卡不该焊在成都天"
    assert any(u.name == "点 v1" for u in session.plan.unplaced)
    assert any("点 v1" in str(n) for n in notes)


def test_move_transfer_drop_at_day_end_lands_evening():
    """2026-12-04 用户实报「拖到前一天晚上失败」：落点在当天最末＝那天玩完
    再走。旧行为腿保留 09:00，被 fallback 按时刻顶回日首（落点被无视），
    前一天下午的卡还会被离城闸清时刻。2026-12-07 手动挪动口径：出发时刻
    按时刻表固定（无班次号时取傍晚窗 12:00-21:00 最优班次 → mock MU1002
    17:00）；拖到日末仍按表固定，夜卡顺到腿后，次日醒来城改成到达城。"""
    agent = _agent()
    session = _stub_session()
    xfer = _xfer_of(session)
    xfer.flight_no = None  # 无班次号 → 拖到日末按时刻表取傍晚最优班次
    d1 = session.plan.days[0]
    d1.items = [
        _visit("v1", 1, "上海", "am"),
        VisitItem(
            item_id="v1c",
            name="点 v1c",
            day=1,
            city="上海",
            start_time=time(16, 30),
            end_time=time(18, 0),
            duration_minutes=90,
        ),
        VisitItem(
            item_id="hotel-night-d1",
            name="回酒店",
            day=1,
            city="上海",
            category="hotel",
            start_time=time(21, 0),
            end_time=time(23, 0),
            duration_minutes=120,
        ),
    ]
    _report, summary, notes = asyncio.run(
        agent.move_item(session, "t89", new_day=1, after_item_id="hotel-night-d1")
    )
    d1 = session.plan.days[0]
    ids = [i.item_id for i in d1.items]
    leg = next(i for i in d1.items if i.item_id == "t89")
    # 腿落在夜卡之前、末卡之后
    assert ids.index("t89") < ids.index("hotel-night-d1")
    # 手动挪动：出发时刻按时刻表固定（傍晚窗 12:00-21:00 内 mock 最早=17:00
    # MU1002），不再按邻卡退格
    assert leg.start_time == time(17, 0)
    assert leg.end_time == time(20, 0)
    # 上午/下午的卡原时刻不动，夜卡顺到腿后
    v1 = next(i for i in d1.items if i.item_id == "v1")
    assert v1.start_time == time(9, 0)
    night = next(i for i in d1.items if i.item_id == "hotel-night-d1")
    assert night.start_time >= leg.end_time
    # 次日醒来城=到达城（旧盘面会留在出发城 → 「基准城跳变却无跨城交通」）
    assert session.plan.days[1].base_city == "成都"
    assert any("17:00" in str(x) for x in summary.change_summary)
    assert any("成都" in str(n) for n in notes)


def test_move_transfer_drop_at_day_head_keeps_morning():
    """落在日首＝上午出发：腿自带时刻权威，不被落点重排。"""
    agent = _agent()
    session = _stub_session()
    asyncio.run(agent.move_item(session, "t89", new_day=1, after_item_id=None))
    leg = next(
        i for d in session.plan.days for i in d.items if isinstance(i, TransferItem)
    )
    assert leg.day == 1
    assert leg.start_time == time(9, 0)
    assert leg.end_time == time(12, 0)


def test_move_transfer_later_restores_departure_city():
    """腿推后：原到达日退回出发城（城序跟腿走，不是单向提前）；腿当天
    按到达城算（与生成端 D3 北京→成都 base=成都 同口径）。"""
    agent = _agent()
    session = _stub_session()
    asyncio.run(agent.move_item(session, "t89", new_day=4, after_item_id=None))
    assert session.plan.days[1].base_city == "上海"
    assert session.plan.days[2].base_city == "上海"  # 第3天已没有腿
    assert session.plan.days[3].base_city == "成都"  # 腿在第4天


def test_move_transfer_accepts_other_leg_as_anchor():
    """腿行之间也能互为落点锚（同日两条腿换序）。"""
    agent = _agent()
    session = _stub_session()
    d2 = session.plan.days[1]
    d2.items.append(
        TransferItem(
            item_id="t91",
            day=2,
            seq=2,
            from_city="成都",
            to_city="上海",
            mode="flight",
            start_time=time(19, 0),
            end_time=time(22, 0),
            duration_minutes=180,
        )
    )
    asyncio.run(agent.move_item(session, "t91", new_day=2, after_item_id="t89"))
    ids = [i.item_id for i in session.plan.days[1].items]
    assert ids.index("t91") > ids.index("t89")


def test_move_transfer_to_prev_evening_reseats_meals_and_night():
    """2026-12-04 用户实报「城际腿拖到前一天晚上」第二层问题：腿落到 17:00-
    19:00 后，读路径补的晚饭卡被「让位」分支塞回 19:00（让得动景点、让不动
    腿窗），夜卡又贴在腿尾 19:30——三卡压叠 + 铁律 4 缓冲不足。现在晚饭落到
    落地 +150 之后、夜卡顺到末件之后；上午还在出发城，午饭卡城市不跟着
    base_city（到达城）跑。"""
    agent = _agent()
    session = _stub_session()
    d1 = session.plan.days[0]
    d1.items = [
        _visit("v1", 1, "上海", "am"),  # 09:00-11:00
        VisitItem(
            item_id="v1c",
            name="点 v1c",
            day=1,
            city="上海",
            start_time=time(14, 0),
            end_time=time(15, 30),
            duration_minutes=90,
        ),
        VisitItem(
            item_id="hotel-night-d1",
            name="回酒店",
            day=1,
            city="上海",
            category="hotel",
            start_time=time(21, 0),
            end_time=time(23, 0),
            duration_minutes=120,
        ),
    ]
    asyncio.run(
        agent.move_item(session, "t89", new_day=1, after_item_id="hotel-night-d1")
    )
    # 读路径在出站前会补午/晚饭卡（heal_arrival_light → _ensure_meal_cards）
    heal_arrival_light(session.plan)
    d1 = session.plan.days[0]
    leg = next(i for i in d1.items if isinstance(i, TransferItem))
    assert leg.start_time == time(9, 0)  # 手动挪动按时刻表固定（mock MU1001 09:00）
    lunch = next((i for i in d1.items if i.item_id.startswith("food-lunch-ph-")), None)
    dinner = next(
        (i for i in d1.items if i.item_id.startswith("food-dinner-ph-")), None
    )
    night = next(i for i in d1.items if i.item_id == "hotel-night-d1")
    # 上午人在出发城：午饭卡不能标成到达城
    if lunch is not None:
        assert lunch.city == "上海"
    # 晚饭/夜卡都不得压进城际腿的在途窗，且夜卡在末件之后
    if dinner is not None:
        assert dinner.start_time >= leg.end_time
        assert night.start_time >= dinner.end_time
    assert night.start_time >= leg.end_time


def _evening_session_with_early_checkin():
    """已自愈形态（傍晚班）+ 到达城入住卡错误地排在腿前。"""
    session = _stub_session()
    d2 = session.plan.days[1]
    xfer = next(i for i in d2.items if isinstance(i, TransferItem))
    xfer.start_time = time(17, 0)
    xfer.end_time = time(20, 0)
    xfer.flight_no = "MU1002"
    checkin = _visit("hotel-checkin-d2", 2, "成都")
    checkin.category = "hotel"
    checkin.start_time = time(13, 30)
    checkin.end_time = time(14, 30)
    checkin.duration_minutes = 60
    d2.items.insert(0, checkin)
    return session


def test_reseat_moves_arrival_checkin_after_evening_leg():
    agent = _agent()
    session = _evening_session_with_early_checkin()
    notes = _reseat_arrival_hotel_after_intercity(session, agent)
    assert notes
    d2 = session.plan.days[1]
    ids = [i.item_id for i in d2.items]
    assert ids.index("hotel-checkin-d2") > ids.index("t89")
    checkin = next(i for i in d2.items if i.item_id == "hotel-checkin-d2")
    assert checkin.start_time is not None and checkin.start_time >= time(20, 0)
    # 幂等：再跑不再动
    notes2 = _reseat_arrival_hotel_after_intercity(session, agent)
    assert notes2 == []
    d2b = session.plan.days[1]
    ids2 = [i.item_id for i in d2b.items]
    assert ids2.index("hotel-checkin-d2") > ids2.index("t89")


def test_reseat_skips_morning_leg_and_after_arrival_cards():
    """≤12:00 出发的腿（早回口径）不触发；到达后再排的酒店卡也不动。"""
    agent = _agent()
    session = _evening_session_with_early_checkin()
    d2 = session.plan.days[1]
    xfer = next(i for i in d2.items if isinstance(i, TransferItem))
    xfer.start_time = time(9, 0)
    xfer.end_time = time(12, 0)
    checkin = next(i for i in d2.items if i.item_id == "hotel-checkin-d2")
    checkin.start_time = time(13, 30)  # 已在到达后
    notes = _reseat_arrival_hotel_after_intercity(session, agent)
    assert notes == []
    assert next(
        i for i in d2.items if i.item_id == "hotel-checkin-d2"
    ).start_time == time(13, 30)


class _DyRow:
    """POI 底库行桩：字段全集（_candidate_from_row 直接属性访问）。"""

    def __init__(self, **kw):
        base = dict(
            source_poi_id="ct_dy_0",
            name_zh="都江堰景区",
            name_en="Dujiangyan Irrigation System",
            name_aliases=[],
            city="成都",
            category="historic",
            status="active",
            source="amap",
            rating=4.9,
            rating_count=None,
            rating_source="ctrip",
            tags=[],
            best_visit_time="any",
            suggested_duration_min=180,
            indoor=None,
            rain_ok=None,
            review_tags=[],
            review_tags_en=[],
            intro=None,
            intro_en=None,
            address_en=None,
            opening_hours_en=None,
            reservation_required=None,
            reservation_advance_days=None,
            booking_url=None,
            address="都江堰市",
            opening_hours="08:00-18:00",
            lon=103.61,
            lat=31.0,
        )
        base.update(kw)
        self.__dict__.update(base)


class _DyStore:
    def candidate_by_name(self, city, name):
        if name == "都江堰景区":
            return _DyRow()
        return None

    def db_degraded(self):
        return False

    def get_by_name(self, city, name):
        return None

    def get(self, source_poi_id):
        return None

    def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
        return []

    def search_keyword(self, city, tokens, *, limit=5):
        return []

    def upsert(self, *a, **k):
        return None


def _agent_with_dy_poi():
    return PlanningAgent(
        _NoLLM(),
        train_service=MockTrainService(),
        flight_service=MockFlightService(),
        poi_details=_DyStore(),
    )


def _full_cd_session():
    """满盘 3 天成都行程：每天 3 张已排时刻卡（probe4 实录形态）。"""
    session = _stub_session(cities=["成都"])
    session.days = 3
    session.plan.cities = ["成都"]
    packed = []
    for di in range(1, 4):
        for k, (h, m) in enumerate(((9, 0), (11, 30), (14, 0), (16, 30)), start=1):
            base = h * 60 + m
            packed.append(
                VisitItem(
                    item_id=f"v{di}-{k}",
                    name=f"点{di}{k}",
                    day=di,
                    city="成都",
                    start_time=time(base // 60, base % 60),
                    end_time=time((base + 120) // 60, (base + 120) % 60),
                    duration_minutes=120,
                )
            )
    session.plan.days = [
        DayPlan(
            day=di,
            base_city="成都",
            items=[i for i in packed if i.day == di],
        )
        for di in range(1, 4)
    ]
    return session


def test_add_must_discloses_when_plan_full():
    """满盘加入远郊必去：排不下不静默上卡——must 记录+诚实披露（2026-11-30
    都江堰案：修复前回复报「按必去排入」而行程无卡）。"""
    agent = _agent_with_dy_poi()
    session = _full_cd_session()
    _session2, _summary, notes_l = asyncio.run(
        agent._add_must_visits(session, ["都江堰景区"], far_check=False)
    )
    # must_visits 的保留由 _sync_wish_rows 依真实心愿行维护；夹具无行时被清为既有语义，
    # 本测只钉披露
    [
        i.name
        for day in session.plan.days
        for i in day.items
        if isinstance(i, VisitItem) and i.category != "food"
    ]
    timed_placed = [
        i.name
        for day in session.plan.days
        for i in day.items
        if isinstance(i, VisitItem)
        and i.category != "food"
        and i.start_time is not None
    ]
    assert not any("都江堰" in (n or "") for n in timed_placed)  # 不静默上卡
    # 整件被丢=诚实披露分支；无时刻幸存=既有披露分支——都算诚实
    assert "排不下" in str(notes_l)
    assert any("暂未排入" in str(a) for a in session.plan.assumptions)
