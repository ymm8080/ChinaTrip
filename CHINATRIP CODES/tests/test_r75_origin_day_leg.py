# -*- coding: utf-8 -*-
"""R75：day1 标签≠出发城时补去程城际腿（2026-12-01 用户实报）。

线上取证（会话 ts-20261201091503192095，上海→杭州 2 天）：C-17 缺省零
约束下求解器把目的地自由分到 day1 是合法解，而装配层 xfer 扫描从 day2
起——day1 永远没有去程腿，行程从目的地「无来路」开局。修复：装配出口
按同一口径补 xfer-d1（origin→day1 标签城）。守门：正常序/单城/空 day1/
首卡已是腿 → 零动作；反序盘 d1 去程 + d2 返城两张共存。
"""

from __future__ import annotations

from app.services.itinerary.models import TransferItem, VisitItem
from app.services.trip_solver.assembly.materialize import materialize_plan
from app.services.trip_solver.types import (
    CandidateItem,
    FactSnapshot,
    Solution,
    SolutionItem,
    TripRequest,
)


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


def _snapshot(cities, candidates):
    req = TripRequest(days=len(cities) if cities else 2, cities=tuple(cities))
    return FactSnapshot(schema_version=1, request=req, candidates=tuple(candidates))


def _sol(placements):
    return Solution(
        status="OPTIMAL",
        items=[
            SolutionItem(cid=cid, day=day, start_min=s, end_min=s + 120)
            for cid, day, s in placements
        ],
    )


_HZ = ("hz", "西湖", "杭州", "ct_hz_1", 120.15, 30.25)
_SH = ("sh", "外滩", "上海", "ct_sh_1", 121.49, 31.23)


def _leg_of(plan, day_no, item_id):
    for it in plan.days[day_no - 1].items:
        if it.item_id == item_id:
            return it
    return None


def test_origin_leg_inserted_when_day1_is_destination():
    """反序解（day1=杭州/day2=上海）：day1 补上海→杭州去程腿。"""
    snap = _snapshot(["上海", "杭州"], [_cand(*_HZ), _cand(*_SH)])
    plan = materialize_plan(_sol([("hz", 1, 540), ("sh", 2, 540)]), snap)
    leg = _leg_of(plan, 1, "xfer-d1")
    assert leg is not None
    assert isinstance(leg, TransferItem)
    assert leg.from_city == "上海"
    assert leg.to_city == "杭州"
    assert leg.mode == "train"  # 沪杭 ~160km ≤600 火车口径
    assert leg.start_time is not None and leg.end_time is not None
    assert leg.duration_minutes == 120
    # day2 标签跳变的 xfer-d2（杭州→上海）照旧在场（既有循环语义不变）
    ret = _leg_of(plan, 2, "xfer-d2")
    assert ret is not None
    assert ret.from_city == "杭州" and ret.to_city == "上海"


def test_no_origin_leg_when_day1_is_origin():
    """正常序（day1=上海=出发城）：不补腿，现行为零变化。"""
    snap = _snapshot(["上海", "杭州"], [_cand(*_HZ), _cand(*_SH)])
    plan = materialize_plan(_sol([("sh", 1, 540), ("hz", 2, 540)]), snap)
    assert _leg_of(plan, 1, "xfer-d1") is None
    # day1→day2 跳变（上海→杭州）由既有循环补 xfer-d2
    fwd = _leg_of(plan, 2, "xfer-d2")
    assert fwd is not None and fwd.from_city == "上海" and fwd.to_city == "杭州"


def test_no_origin_leg_when_day1_empty():
    """day1 空盘（候选全落 day2）：零动作。"""
    snap = _snapshot(["上海", "杭州"], [_cand(*_HZ), _cand(*_SH)])
    plan = materialize_plan(_sol([("hz", 2, 540), ("sh", 2, 600)]), snap)
    assert _leg_of(plan, 1, "xfer-d1") is None


def test_no_origin_leg_single_city():
    """单城行程：零动作。"""
    snap = _snapshot(["上海"], [_cand(*_SH)])
    plan = materialize_plan(_sol([("sh", 1, 540)]), snap)
    assert _leg_of(plan, 1, "xfer-d1") is None


def test_origin_leg_flight_mode_over_600km():
    """>600km 反序解：去程腿走航班口径（150 分钟）。"""
    bj = ("bj", "故宫", "北京", "ct_bj_1", 116.40, 39.90)
    snap = _snapshot(["上海", "北京"], [_cand(*bj), _cand(*_SH)])
    plan = materialize_plan(_sol([("bj", 1, 540), ("sh", 2, 540)]), snap)
    leg = _leg_of(plan, 1, "xfer-d1")
    assert leg is not None
    assert leg.from_city == "上海" and leg.to_city == "北京"
    assert leg.mode == "flight"
    assert leg.duration_minutes == 150


def test_origin_leg_roundtrip_closed_shape():
    """闭合 [上海,杭州,上海] 3 天反序解：d1 去程与既有 return/循环段共存。"""
    hz2 = ("hz2", "灵隐寺", "杭州", "ct_hz_2", 120.10, 30.24)
    snap = _snapshot(["上海", "杭州", "上海"], [_cand(*_HZ), _cand(*_SH), _cand(*hz2)])
    plan = materialize_plan(
        _sol([("hz", 1, 540), ("hz2", 2, 540), ("sh", 3, 540)]), snap
    )
    assert _leg_of(plan, 1, "xfer-d1") is not None
    assert _leg_of(plan, 1, "xfer-d1").from_city == "上海"
    # day2 标签=day1 标签（同杭州）→ 无跳变腿；day3 上海←杭州跳变腿由循环补
    assert _leg_of(plan, 3, "xfer-d3") is not None
    # 末日标签=出发城 → xfer-return 段不补（既有口径不变）
    assert not [i for i in plan.days[-1].items if i.item_id.startswith("xfer-return")]
    # day1 首卡是去程腿（屏障语义：插在日始头位）
    assert plan.days[0].items[0].item_id == "xfer-d1"


def test_unplaced_visititem_shape_unaffected():
    """普通 VisitItem 卡形状不受影响（腿插入只动 day1 头部）。"""
    snap = _snapshot(["上海", "杭州"], [_cand(*_HZ), _cand(*_SH)])
    plan = materialize_plan(_sol([("hz", 1, 540), ("sh", 2, 540)]), snap)
    d1_visits = [i for i in plan.days[0].items if isinstance(i, VisitItem)]
    assert any(i.city == "杭州" for i in d1_visits)
