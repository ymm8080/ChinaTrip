# -*- coding: utf-8 -*-
"""R84：per-leg 手动改乘权威跨引擎 replan 透传（2026-12-04）。

链路：api 改乘/班次号端点 → session.leg_overrides（OD 键）→ 重解缝
snapshot_from_request → FactSnapshot.leg_overrides（可哈希元组编码）→
materialize 建腿时 _apply_leg_override（mode 改写+时长重算、班次号落
train_no/flight_no）。此前手动选择只活在旧 plan 上，重解重建腿即丢。
"""

from __future__ import annotations

from types import SimpleNamespace

from app.services.itinerary.models import DayPlan, ItineraryPlan, TransferItem
from app.services.trip_solver.assembly.materialize import (
    _apply_leg_override,
    _leg_override,
    materialize_plan,
)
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


def _snapshot(cities, candidates, overrides=(), days=None):
    req = TripRequest(
        days=days if days is not None else len(cities), cities=tuple(cities)
    )
    return FactSnapshot(
        schema_version=1,
        request=req,
        candidates=tuple(candidates),
        leg_overrides=overrides,
    )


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


def _mid_leg(plan):
    return next(
        i for i in plan.days[1].items if getattr(i, "item_id", "") == "xfer-d2"
    )


def test_lookup_decodes_tuple_encoding():
    snap = _snapshot(
        ["北京", "西安"],
        [_cand(*_BJ), _cand(*_XA)],
        overrides=(("北京>西安", (("mode", "train"), ("number", "G99"))),),
    )
    assert _leg_override(snap, "北京", "西安") == {"mode": "train", "number": "G99"}
    assert _leg_override(snap, "北京市", "西安市") == {
        "mode": "train",
        "number": "G99",
    }
    assert _leg_override(snap, "西安", "北京") == {}  # 方向独立


def test_mode_override_rewrites_default_flight_leg():
    """北京→西安 910km 默认航班；override train → 火车 120 分、end 重算。"""
    snap = _snapshot(
        ["北京", "西安"],
        [_cand(*_BJ), _cand(*_XA)],
        overrides=(("北京>西安", (("mode", "train"),)),),
    )
    plan = materialize_plan(_sol([("bj", 1, 540), ("xa", 2, 540)]), snap)
    leg = _mid_leg(plan)
    assert leg.mode == "train"
    assert leg.duration_minutes == 120
    assert str(leg.start_time) == "08:30:00"
    assert str(leg.end_time) == "10:30:00"  # 08:30+120 重算


def test_number_override_stamps_flight_no_on_default_leg():
    """默认航班腿 + 班次号 override → flight_no 落卡（无 mode 不改腿别）。"""
    snap = _snapshot(
        ["北京", "西安"],
        [_cand(*_BJ), _cand(*_XA)],
        overrides=(("北京>西安", (("number", "MU1001"),)),),
    )
    plan = materialize_plan(_sol([("bj", 1, 540), ("xa", 2, 540)]), snap)
    leg = _mid_leg(plan)
    assert leg.mode == "flight"  # 910km 距离闸默认
    assert leg.flight_no == "MU1001"
    assert leg.train_no is None


def test_no_override_leaves_leg_untouched():
    snap = _snapshot(["北京", "西安"], [_cand(*_BJ), _cand(*_XA)])
    plan = materialize_plan(_sol([("bj", 1, 540), ("xa", 2, 540)]), snap)
    leg = _mid_leg(plan)
    assert leg.mode == "flight" and leg.duration_minutes == 150
    assert leg.flight_no is None and leg.train_no is None


def test_closed_return_leg_override_applies():
    """闭合返程腿（西安>北京）按自己的 OD 键吃 override。"""
    snap = _snapshot(
        ["北京", "西安", "北京"],
        [_cand(*_BJ), _cand(*_XA)],
        overrides=(("西安>北京", (("mode", "flight"), ("number", "CA1234"))),),
        days=3,
    )
    plan = materialize_plan(
        _sol([("bj", 1, 540), ("xa", 2, 540), ("xa", 3, 540)]), snap
    )
    legs = [
        i
        for i in plan.days[2].items
        if getattr(i, "item_id", "") == "xfer-return-d3"
    ]
    assert len(legs) == 1
    leg = legs[0]
    assert leg.mode == "flight" and leg.duration_minutes == 150
    assert leg.flight_no == "CA1234"
    assert str(leg.end_time) == "19:30:00"  # 17:00+150


def test_apply_override_ignores_unknown_mode():
    leg = TransferItem(
        item_id="xfer-d2",
        day=2,
        seq=0,
        from_city="北京",
        to_city="西安",
        mode="flight",
        duration_minutes=150,
    )
    snap = _snapshot(
        ["北京", "西安"],
        [_cand(*_BJ), _cand(*_XA)],
        overrides=(("北京>西安", (("mode", "rocket"),)),),
    )
    _apply_leg_override(snap, leg)
    assert leg.mode == "flight" and leg.duration_minutes == 150


def test_record_leg_override_api_helper():
    """api 侧记录：改乘后的 TransferItem → session.leg_overrides（OD 键）。"""
    from app.api.plan import _record_leg_override

    leg = TransferItem(
        item_id="xfer-d2",
        day=2,
        seq=0,
        from_city="北京市",
        to_city="西安",
        mode="flight",
        flight_no="MU1001",
    )
    plan = ItineraryPlan(
        itinerary_id="x",
        cities=["北京", "西安"],
        days=[
            DayPlan(day=1, base_city="北京", items=[]),
            DayPlan(day=2, base_city="西安", items=[leg]),
        ],
        assumptions=[],
    )
    session = SimpleNamespace(plan=plan, leg_overrides={})
    _record_leg_override(session, "xfer-d2")
    assert session.leg_overrides == {
        "北京>西安": {"mode": "flight", "number": "MU1001"}
    }
    # 未知 item / 非腿卡：零动作
    _record_leg_override(session, "nope")
    assert len(session.leg_overrides) == 1
