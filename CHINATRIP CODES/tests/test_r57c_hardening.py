# -*- coding: utf-8 -*-
"""R57c 部署硬化三件套测试（2026-11-29「YOU GO ON TILL COMPLETE」）：

1. C-4 手动改乘/班次号回填：目的地钉住冲突当轮披露（`_intercity_manual_change_notes`
   纯函数 + 端点接线源码门），酒店重座复用 `_reseat_arrival_hotel_after_intercity`
   （已有专测，此处只钉接线）。
2. C-6 annotate 收口：当日存在 taxi-board-* 时，同日其它卡出向接驳明细
   （mode=access、非回城）的打车段字段清零；回城明细与无打车卡日零扰动。
3. C-7 H5 静态响应 Cache-Control: no-cache（`_RevalidatedStaticFiles`）。
"""

from datetime import time

from fastapi.testclient import TestClient

from app.api.plan import _intercity_manual_change_notes
from app.main import app
from app.services.agent.plan import PlanSession
from app.services.itinerary import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    TransferItem,
    VisitItem,
)
from app.services.itinerary.legs import _scrub_board_day_taxi_fields


def _session_with_intercity(pinned_sight=True, morning=False):
    """单日盘：上海→成都傍晚（或早晨）城际腿 + 目的地钉住/非钉住卡。"""
    dep = time(9, 0) if morning else time(17, 0)
    arr = time(12, 0) if morning else time(20, 0)
    xfer = TransferItem(
        item_id="t90",
        name="上海 → 成都",
        day=4,
        seq=1,
        category="transfer",
        from_city="上海",
        to_city="成都",
        mode="flight",
        flight_no="MU1002",
        start_time=dep,
        end_time=arr,
        duration_minutes=180,
    )
    sight = VisitItem(
        item_id="v1",
        name="什刹海",
        day=4,
        seq=2,
        category="sight",
        city="成都",
        pinned=pinned_sight,
        start_time=time(14, 30),
        end_time=time(16, 0),
        duration_minutes=90,
        location=GeoPoint(lon=104.05, lat=30.75),
    )
    plan = ItineraryPlan(
        itinerary_id="x",
        cities=["上海", "成都"],
        days=[DayPlan(day=4, base_city="成都", items=[xfer, sight])],
        start_date="2026-12-03",
    )
    session = PlanSession(
        session_id="s-r57c",
        device_id="d-r57c",
        cities=["上海", "成都"],
        days=4,
    )
    session.plan = plan
    return session


def test_manual_change_notes_flags_pinned_before_arrival():
    notes = _intercity_manual_change_notes(_session_with_intercity(True))
    assert len(notes) == 1
    assert "什刹海" in notes[0]
    assert "14:30" in notes[0] and "20:00" in notes[0]


def test_manual_change_notes_silent_without_conflict():
    # 非钉住卡：用户可重排，不当矛盾披露
    assert _intercity_manual_change_notes(_session_with_intercity(False)) == []
    # 早晨到达（<12:00 出发不在判据内）
    morning = _session_with_intercity(True, morning=True)
    assert _intercity_manual_change_notes(morning) == []


def test_mode_and_number_endpoints_wire_reseat_and_notes():
    """端点接线源码门：改乘/班次号两条路都要走 reseat + 冲突披露。"""
    import io
    import os

    src = io.open(
        os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "app",
            "api",
            "plan.py",
        ),
        encoding="utf-8",
    ).read()
    assert src.count("_intercity_manual_change_notes(session)") >= 2  # 两端点接线
    assert (
        src.count(
            "_reseat_arrival_hotel_after_intercity(\n        session, agent\n    )"
        )
        >= 2
    )


def test_scrub_zeroes_shuttle_taxi_fields_on_board_days():
    def _card(item_id, name, seq):
        c = VisitItem(
            item_id=item_id,
            name=name,
            day=3,
            seq=seq,
            category="sight",
            city="北京",
            location=GeoPoint(lon=116.4, lat=40.0),
        )
        c.next_leg_detail = {
            "mode": "access",
            "taxi_km": 3.3,
            "taxi_minutes": 19,
            "taxi_cost": 14,
            "access_cost": 20,
            "options": [
                {
                    "mode": "shuttle",
                    "taxi_km": 3.3,
                    "taxi_minutes": 19,
                    "taxi_cost": 14,
                }
            ],
        }
        return c

    board = VisitItem(
        item_id="taxi-board-d3-1",
        name="🚕 打车前往乘车点",
        day=3,
        seq=3,
        category="transfer",
        city="北京",
    )
    day = DayPlan(
        day=3,
        base_city="北京",
        items=[_card("v1", "鸟巢", 1), _card("v2", "前门大街", 2), board],
    )
    plan = ItineraryPlan(itinerary_id="x", cities=["北京"], days=[day])
    _scrub_board_day_taxi_fields(plan)
    for c in (plan.days[0].items[0], plan.days[0].items[1]):
        d = c.next_leg_detail
        assert d["taxi_km"] == 0.0 and d["taxi_minutes"] == 0 and d["taxi_cost"] == 0
        assert d["options"][0]["taxi_km"] == 0.0
    # 打车卡自身无 access 明细，不受影响
    assert (
        not isinstance(getattr(plan.days[0].items[2], "next_leg_detail", None), dict)
        or plan.days[0].items[2].next_leg_detail.get("mode") != "access"
    )


def test_scrub_skips_return_direction_and_clean_days():
    ret = VisitItem(
        item_id="v9",
        name="回城卡",
        day=5,
        seq=1,
        category="sight",
        city="北京",
    )
    ret.next_leg_detail = {
        "mode": "access",
        "direction": "return",
        "taxi_km": 9.9,
        "taxi_minutes": 30,
        "taxi_cost": 27,
    }
    plain = VisitItem(
        item_id="v8",
        name="普通卡",
        day=5,
        seq=2,
        category="sight",
        city="北京",
    )
    plain.next_leg_detail = {"mode": "access", "taxi_km": 2.0, "taxi_minutes": 10}
    board = VisitItem(
        item_id="taxi-board-d5-1",
        name="🚕 打车",
        day=5,
        seq=3,
        category="transfer",
        city="北京",
    )
    plan = ItineraryPlan(
        itinerary_id="x",
        cities=["北京"],
        days=[DayPlan(day=5, base_city="北京", items=[ret, plain, board])],
    )
    _scrub_board_day_taxi_fields(plan)
    # 回城明细不动（R62 口径：回城尾段打车行保留）
    assert ret.next_leg_detail["taxi_km"] == 9.9
    # 同日非回城 access 明细照清
    assert plain.next_leg_detail["taxi_km"] == 0.0


def test_h5_static_responses_carry_no_cache():
    """C-7：/h5 静态响应必须带 Cache-Control: no-cache（毒缓存副本坑）。"""
    client = TestClient(app)
    r = client.get("/h5/")
    assert r.status_code == 200
    assert "no-cache" in (r.headers.get("cache-control") or "").lower()
    r2 = client.get("/h5/index.html")
    assert r2.status_code == 200
    assert "no-cache" in (r2.headers.get("cache-control") or "").lower()
