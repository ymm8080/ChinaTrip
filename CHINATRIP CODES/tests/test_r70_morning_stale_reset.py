# -*- coding: utf-8 -*-
"""R70 晨卡「日始前残值」复位回归（2026-11-30 用户实录「DAY7 第一站
故宫博物院，酒店出发 06:27」）。

根因：第 7 天原首站=升旗场次卡（fixed_sessions 07:27），晨卡 06:27 =
07:27 − 30（起程）− 30（打包窗），当时设计内正确；用户在确认清单里把
升旗卡去掉后首站变故宫 09:00，但 reanchor「只回拨不后移」、残值复位
只覆盖转场/空天——06:27 残值永挂（06:57 出发 + 33 分车程 = 07:30 到
场空等 90 分钟）。钉住：景点日无活锚的残值复位、用户权威三闸
（pinned / depart_locked / access_chosen_depart）、活锚在场不误伤。
"""

from datetime import time

from app.services.agent.hotel_stays import reanchor_hotel_mornings
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    TransferItem,
    VisitItem,
)


def _morning(day, *, start=(6, 27), end=(6, 57), pinned=False, **kw):
    card = VisitItem(
        item_id=f"hotel-morning-d{day}",
        name="🏨 从酒店出发（今日起点）",
        category="hotel",
        city="北京",
        day=day,
        start_time=time(*start),
        end_time=time(*end),
        duration_minutes=(end[0] * 60 + end[1]) - (start[0] * 60 + start[1]),
        pinned=pinned,
        soft_pin=True,
        **kw,
    )
    card.anchor_location = GeoPoint(lon=116.4074, lat=39.9042)
    return card


def _sight(item_id, day, start, end, **kw):
    return VisitItem(
        item_id=item_id,
        name=item_id,
        city="北京",
        day=day,
        start_time=time(*start),
        end_time=time(*end),
        duration_minutes=(end[0] * 60 + end[1]) - (start[0] * 60 + start[1]),
        **kw,
    )


def _day7(*items):
    return DayPlan(day=7, base_city="北京", items=list(items))


def test_flag_anchor_removed_residual_resets_to_day_start():
    dp = _day7(_morning(7), _sight("gugong", 7, (9, 0), (11, 30)))
    reanchor_hotel_mornings([dp])
    card = dp.items[0]
    assert (card.start_time, card.end_time) == (time(8, 30), time(9, 0))
    assert (dp.items[1].start_time, dp.items[1].end_time) == (
        time(9, 0),
        time(11, 30),
    )


def test_reset_is_idempotent():
    dp = _day7(_morning(7), _sight("gugong", 7, (9, 0), (11, 30)))
    reanchor_hotel_mornings([dp])
    assert dp.items[0].start_time == time(8, 30)
    reanchor_hotel_mornings([dp])
    assert (dp.items[0].start_time, dp.items[0].end_time) == (
        time(8, 30),
        time(9, 0),
    )


def test_live_flag_session_keeps_early_card():
    flag = _sight("guangchang", 7, (7, 27), (8, 57), fixed_sessions=[time(7, 27)])
    dp = _day7(_morning(7), flag)
    reanchor_hotel_mornings([dp])
    assert (dp.items[0].start_time, dp.items[0].end_time) == (
        time(6, 27),
        time(6, 57),
    )


def test_user_pinned_early_card_untouched():
    dp = _day7(_morning(7, pinned=True), _sight("gugong", 7, (9, 0), (11, 30)))
    reanchor_hotel_mornings([dp])
    assert dp.items[0].start_time == time(6, 27)


def test_depart_locked_early_card_untouched():
    dp = _day7(_morning(7, depart_locked=True), _sight("gugong", 7, (9, 0), (11, 30)))
    reanchor_hotel_mornings([dp])
    assert dp.items[0].start_time == time(6, 27)


def test_chosen_depart_early_card_untouched():
    dp = _day7(
        _morning(7, access_chosen_depart="07:15"),
        _sight("gugong", 7, (9, 0), (11, 30)),
    )
    reanchor_hotel_mornings([dp])
    assert dp.items[0].start_time == time(6, 27)


def test_engine_outbound_day_untouched():
    ob = _sight("access-out-gugong", 7, (8, 52), (9, 22))
    dp = _day7(_morning(7), ob, _sight("gugong", 7, (9, 0), (11, 30)))
    reanchor_hotel_mornings([dp])
    assert dp.items[0].start_time == time(6, 27)


def test_verified_hotel_residual_resets_too():
    m = _morning(7)
    m.poi_id = "poi-real-hotel"  # 已验证酒店：身份不动，残值时刻复位（二拍）
    dp = _day7(m, _sight("gugong", 7, (9, 0), (11, 30)))
    reanchor_hotel_mornings([dp])
    assert (m.start_time, m.end_time) == (time(8, 30), time(9, 0))
    assert m.poi_id == "poi-real-hotel"


def test_verified_hotel_with_depart_locked_untouched():
    m = _morning(7, poi_id="poi-real-hotel", depart_locked=True)
    dp = _day7(m, _sight("gugong", 7, (9, 0), (11, 30)))
    reanchor_hotel_mornings([dp])
    assert m.start_time == time(6, 27)


def test_transfer_day_stale_residual_still_resets():
    # 转场件首件 + 06:00 残值（2026-11-22 D5 案口径）：窗唯一日仍允许后移，
    # 卡贴值机缓冲（departure_buffer_minutes(flight)=150 → 09:00 离店）。
    transfer = TransferItem(
        item_id="t7-1",
        day=7,
        seq=1,
        from_city="北京",
        to_city="上海",
        mode="flight",
        start_time=time(12, 0),
        end_time=time(14, 30),
        duration_minutes=150,
    )
    dp = _day7(_morning(7, start=(6, 0), end=(6, 30)), transfer)
    reanchor_hotel_mornings([dp])
    assert (dp.items[0].start_time, dp.items[0].end_time) == (
        time(9, 0),
        time(9, 30),
    )
