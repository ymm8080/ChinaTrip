# -*- coding: utf-8 -*-
"""R40 (2026-11-25): late tail must-visit → pull the day's first shuttle earlier.

Live repro: 北京 Day3 慕田峪长城 + 北京奥林匹克公园 + 鸟巢(国家体育场).
The 3s coverage-capped solve stops the remote outbound at 09:30 (the
earliest-bus preference lives in a deeper objective tier that never runs),
so the city returns 18:08 and the last must (鸟巢) lands at 20:30+ — later
than the 21:00 stop-entry. Choosing the earliest departable bus (08:30)
via the existing R19 ``chosen_depart`` path pulls the whole chain earlier
(回城 16:08 → 鸟巢 17:23). These tests lock the pure decision logic + the
accept/reject guard; they do not depend on a real CP-SAT solve.
"""

from datetime import time
from types import SimpleNamespace

from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem
from app.services.trip_solver import live
from app.services.trip_solver.entry import ENGINE_CPSAT
from app.services.trip_solver.model.c05_c08 import DEFAULT_FIRST_SHUTTLE_MIN
from app.services.trip_solver.types import (
    AccessProfile,
    CandidateItem,
    FactSnapshot,
    RequestedItem,
    TripRequest,
)


def _sight(cid, *, must_rid=None, start=None, poi_id=None, category="attraction"):
    it = VisitItem(
        item_id=cid,
        name=cid,
        city="北京",
        day=3,
        category=category,
        duration_minutes=90,
        location=GeoPoint(lon=116.4, lat=39.9),
        start_time=start,
        end_time=None,
        poi_id=poi_id,
    )
    return it, must_rid


def _plan(items):
    return ItineraryPlan(
        itinerary_id="t40",
        cities=["北京"],
        days=[DayPlan(day=3, base_city="北京", items=items)],
    )


def _cand(cid, rid, poi_id=None, chosen_depart=None, category="attraction"):
    return CandidateItem(
        cid=cid,
        name=cid,
        rid=rid,
        poi_id=poi_id,
        chosen_depart=chosen_depart,
        category=category,
    )


def _profile(to_poi, departures):
    return AccessProfile(
        gateway="前门",
        to_poi=to_poi,
        ride_minutes=90,
        wait_minutes=0,
        last_mile_minutes=8,
        departures=tuple(departures),
        returns=("14:30", "15:30", "16:30"),
    )


def _outcome(items, cids, *, start_mins=None):
    start_mins = start_mins or {}
    sol_items = [
        SimpleNamespace(cid=c, day=3, start_min=start_mins.get(c, 600)) for c in cids
    ]
    return SimpleNamespace(
        engine=ENGINE_CPSAT,
        plan=_plan(items),
        solution=SimpleNamespace(items=sol_items),
        disclosures=[],
    )


def _snap(cands, rids, profiles=()):
    return FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=4,
            cities=("北京",),
            musts=tuple(RequestedItem(rid=r, name=r) for r in rids),
        ),
        candidates=tuple(cands),
        access_profiles=tuple(profiles),
    )


# ---- _latest_must_start -------------------------------------------------


def test_latest_must_start_finds_late_tail():
    nest, _ = _sight("nest", start=time(20, 45))
    o = _outcome([nest], ["nest"], start_mins={"nest": 20 * 60 + 45})
    snap = _snap([_cand("nest", "r-nest")], ["r-nest"])
    assert live._latest_must_start(o, snap) == (3, 20 * 60 + 45)


def test_latest_must_start_ignores_structural_cards():
    dinner, _ = _sight("dinner", start=time(20, 30), category="food")
    nest, _ = _sight("nest", start=time(17, 23))
    o = _outcome(
        [dinner, nest], ["dinner", "nest"], start_mins={"dinner": 1230, "nest": 1043}
    )
    snap = _snap(
        [_cand("dinner", "r-d", category="food"), _cand("nest", "r-nest")],
        ["r-d", "r-nest"],
    )
    # dinner is food → excluded; nest 17:23 is the latest counted must
    assert live._latest_must_start(o, snap) == (3, 17 * 60 + 23)


# ---- _earliest_shuttle_snapshot ----------------------------------------


def test_earliest_shuttle_snapshot_picks_0830_not_0730():
    mty = _cand("mty", "r-mty", poi_id="p-mty")
    # the remote card itself must be on the plan (matched by poi_id)
    remote_card, _ = _sight("mty-card", poi_id="p-mty")
    plan = _plan([remote_card])
    snap = _snap(
        [mty],
        ["r-mty"],
        [_profile("p-mty", ["07:30", "08:30", "09:30", "10:30"])],
    )
    early = live._earliest_shuttle_snapshot(snap, 3, plan)
    assert early is not None and early is not snap
    assert early.candidates[0].chosen_depart == "08:30"  # 07:30 excluded by floor


def test_earliest_shuttle_snapshot_respects_user_pick():
    mty = _cand("mty", "r-mty", poi_id="p-mty", chosen_depart="09:00")
    nest, _ = _sight("nest", poi_id="p-mty-nest")
    snap = _snap(
        [mty],
        ["r-mty"],
        [_profile("p-mty", ["07:30", "08:30", "09:30"])],
    )
    early = live._earliest_shuttle_snapshot(snap, 3, _plan([nest]))
    assert early is None  # explicit user pick must never be overridden


def test_earliest_shuttle_snapshot_only_placed_remote():
    # profile exists but remote POI is not on the reported day's plan
    mty = _cand("mty", "r-mty", poi_id="p-mty")
    other, _ = _sight("other", poi_id="p-other")
    snap = _snap([mty], ["r-mty"], [_profile("p-mty", ["08:30", "09:30"])])
    assert live._earliest_shuttle_snapshot(snap, 3, _plan([other])) is None


def test_default_floor_is_0830():
    assert DEFAULT_FIRST_SHUTTLE_MIN == 8 * 60 + 30


# ---- tail threshold -----------------------------------------------------


def test_tail_threshold_is_2000():
    assert live.TAIL_LATE_START_MINUTES == 20 * 60
