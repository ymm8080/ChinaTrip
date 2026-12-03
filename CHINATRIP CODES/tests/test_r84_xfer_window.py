# -*- coding: utf-8 -*-
"""R84：城际腿内容感知窗（R76 语义移植到引擎装配层，2026-12-03）。

装配层造腿原恒 8:30 日始——「仅出发城当日有内容」的转场日被强行上午班，
原城上午游玩与 8:30 腿硬冲突。移植 legacy R76 的类级决策：到达城当日有
游玩内容 → 8:30；仅出发城有内容 → 17:00 午后窗（原城留守、傍晚进城，
腿插到夜卡之前保持列表序≈时间序）；两城皆无 → 8:30。闭合返程腿不动。
"""

from __future__ import annotations

from datetime import time
from types import SimpleNamespace

import app.services.trip_solver.assembly.materialize as mat
from app.services.itinerary.models import TransferItem, VisitItem
from app.services.trip_solver.assembly.materialize import (
    _city_day_has_content,
    _xfer_depart_minutes,
    materialize_plan,
)
from app.services.trip_solver.types import (
    CandidateItem,
    FactSnapshot,
    Solution,
    SolutionItem,
    TripRequest,
)


def _visit(item_id, city, day=2, category="sight"):
    return SimpleNamespace(
        item_id=item_id, name=item_id, category=category, city=city, day=day
    )


def _xfer(item_id="xfer-d2", day=2):
    return TransferItem(
        item_id=item_id,
        day=day,
        seq=0,
        from_city="北京",
        to_city="西安",
        mode="flight",
        start_time=time(8, 30),
        end_time=time(11, 0),
        duration_minutes=150,
    )


def test_predicate_skips_transfer_hotel_structural():
    """TransferItem/酒店卡/结构卡前缀都不算内容；真游玩卡才算。"""
    items = [
        _xfer(),
        _visit("hotel-night-d2", "西安", category="hotel"),
        _visit("leg-bridge-d2-1", "西安"),
        _visit("taxi-board-d2-3", "西安"),
        _visit("access-v9", "西安"),
        _visit("xfer-intake-arr-d2", "西安"),
    ]
    assert not _city_day_has_content(items, 2, "西安")
    items.append(_visit("v-xa", "西安"))
    assert _city_day_has_content(items, 2, "西安")


def test_predicate_city_norm_day_match_and_empty():
    items = [_visit("v1", "西安市", day=2)]
    assert _city_day_has_content(items, 2, "西安")
    assert _city_day_has_content(items, 2, "西安市")
    assert not _city_day_has_content(items, 3, "西安")  # 日不匹配
    assert not _city_day_has_content(items, 2, "")  # 空城
    assert not _city_day_has_content(None, 2, "西安")  # 空表


def test_depart_minutes_arrival_content_morning():
    items = [_visit("v-xa", "西安")]
    assert _xfer_depart_minutes(items, 2, "北京", "西安") == 8 * 60 + 30


def test_depart_minutes_only_origin_content_evening():
    items = [_visit("v-bj", "北京")]
    assert _xfer_depart_minutes(items, 2, "北京", "西安") == 17 * 60


def test_depart_minutes_neither_defaults_morning():
    items = [_visit("hotel-n", "西安", category="hotel")]
    assert _xfer_depart_minutes(items, 2, "北京", "西安") == 8 * 60 + 30


def _cand(cid, name, city, poi_id, lon, lat):
    return CandidateItem(
        cid=cid,
        name=name,
        poi_id=poi_id,
        city=city,
        category="sight",
        tier=1,
        lon=lon,
        lat=lat,
        opening_hours="09:00-21:00",
        suggested_duration_min=90,
    )


def _snapshot(cities, candidates, days=None):
    req = TripRequest(
        days=days if days is not None else len(cities), cities=tuple(cities)
    )
    return FactSnapshot(schema_version=1, request=req, candidates=tuple(candidates))


def _sol(placements):
    return Solution(
        status="OPTIMAL",
        items=[
            SolutionItem(cid=cid, day=day, start_min=s, end_min=s + 120)
            for cid, day, s in placements
        ],
    )


_BJ = ("bj", "故宫", "北京", "ct_bj_1", 116.41, 39.92)
_XA = ("xa", "兵马俑", "西安", "ct_xa_1", 109.28, 34.39)
_HZ = ("hz", "西湖", "杭州", "ct_hz_1", 120.15, 30.25)
_SH = ("sh", "外滩", "上海", "ct_sh_1", 121.49, 31.23)


def test_mid_leg_morning_when_arrival_has_content():
    """到达城（西安）当日有游玩卡 → 中途腿 8:30 上午班、居当日首卡。"""
    snap = _snapshot(["北京", "西安"], [_cand(*_BJ), _cand(*_XA)])
    plan = materialize_plan(_sol([("bj", 1, 540), ("xa", 2, 540)]), snap)
    day2 = plan.days[1]
    leg = day2.items[0]
    assert leg.item_id == "xfer-d2"
    assert isinstance(leg, TransferItem)
    assert str(leg.start_time) == "08:30:00"


def test_mid_leg_evening_window_wiring_and_position(monkeypatch):
    """谓词判 17:00 时（monkeypatch 走缝）：腿时刻=17:00、当日无夜卡则
    殿后（列表序≈时间序）、当天游玩卡留在腿前。"""
    monkeypatch.setattr(mat, "_xfer_depart_minutes", lambda *a, **k: 17 * 60)
    snap = _snapshot(["北京", "西安"], [_cand(*_BJ), _cand(*_XA)])
    plan = materialize_plan(_sol([("bj", 1, 540), ("xa", 2, 540)]), snap)
    day2 = plan.days[1]
    legs = [i for i in day2.items if isinstance(i, TransferItem)]
    assert len(legs) == 1
    leg = legs[0]
    assert str(leg.start_time) == "17:00:00"
    assert day2.items[-1] is leg
    visits = [
        i
        for i in day2.items
        if isinstance(i, VisitItem) and not getattr(i, "synthetic", False)
    ]
    assert visits and all(str(i.start_time) < "17:00:00" for i in visits)


def test_day1_origin_leg_morning_when_destination_has_content():
    """R75 day1 去程腿同口径：到达城（杭州）当日有内容 → 8:30。"""
    snap = _snapshot(["上海", "杭州"], [_cand(*_HZ), _cand(*_SH)])
    plan = materialize_plan(_sol([("hz", 1, 540), ("sh", 2, 540)]), snap)
    leg = plan.days[0].items[0]
    assert leg.item_id == "xfer-d1"
    assert leg.from_city == "上海" and leg.to_city == "杭州"
    assert str(leg.start_time) == "08:30:00"


def test_closed_trip_return_leg_stays_1700():
    """闭合返程腿不走谓词：末日无腿时兜底返程恒 17:00、殿后。"""
    snap = _snapshot(["北京", "西安", "北京"], [_cand(*_BJ), _cand(*_XA)], days=3)
    plan = materialize_plan(
        _sol([("bj", 1, 540), ("xa", 2, 540), ("xa", 3, 540)]), snap
    )
    day3 = plan.days[2]
    legs = [i for i in day3.items if isinstance(i, TransferItem)]
    assert len(legs) == 1
    leg = legs[0]
    assert leg.item_id == "xfer-return-d3"
    assert leg.from_city == "西安" and leg.to_city == "北京"
    assert str(leg.start_time) == "17:00:00"
    assert day3.items[-1] is leg
