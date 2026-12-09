# -*- coding: utf-8 -*-
"""R91：C-27 日内地理顺序必须落到真实 C-03/start 顺序。"""

from __future__ import annotations

from dataclasses import replace

from ortools.sat.python import cp_model

from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.model.c01_c04 import build_model
from app.services.trip_solver.model.solve import solve_snapshot
from app.services.trip_solver.types import (
    CandidateItem,
    FactSnapshot,
    FixedPin,
    RequestedItem,
    TripRequest,
)


def _site(cid: str, lon: float, *, cluster: str = "城#g") -> CandidateItem:
    return CandidateItem(
        cid=cid,
        name=cid,
        poi_id="poi-" + cid,
        kind="requested",
        rid="rid-" + cid,
        category="attraction",
        tier=1,
        lon=lon,
        lat=39.9,
        opening_hours="08:00-20:00",
        suggested_duration_min=60,
        city="北京",
        geo_cluster=cluster,
    )


def _snapshot(
    sites: list[CandidateItem],
    starts: dict[str, int],
    *,
    day: int = 1,
    days: int = 1,
    weather=(),
) -> FactSnapshot:
    return FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=days,
            cities=("北京",),
            start_date="2026-12-09",
            musts=tuple(
                RequestedItem(rid=c.rid, name=c.name, poi_id=c.poi_id) for c in sites
            ),
            pins=tuple(
                FixedPin(rid=c.rid, cid=c.cid, day=day, start_min=starts[c.cid])
                for c in sites
            ),
        ),
        candidates=tuple(sites),
        weather=weather,
        source="synthetic-r91-geo-sequence",
    )


def _status(snapshot: FactSnapshot):
    return cp_model.CpSolver().Solve(build_model(enrich(snapshot)).model)


def test_cluster_is_contiguous_in_real_site_start_order():
    sites = [
        _site("a", 116.400),
        _site("outside", 116.401, cluster="城#other"),
        _site("b", 116.402),
    ]
    # site-only 顺序 a → outside → b：同簇 a/b 被插开。三对坐标均在
    # C-03 同址免隔腿半径附近，固定时刻本身满足既有非重叠约束。
    snapshot = _snapshot(
        sites, {"a": 9 * 60, "outside": 11 * 60, "b": 13 * 60}, day=2, days=2
    )
    assert _status(snapshot) == cp_model.INFEASIBLE


def test_fixed_day_cluster_allows_only_geographic_path_or_reverse():
    sites = [_site("a", 116.400), _site("b", 116.410), _site("c", 116.420)]
    forward = {"a": 9 * 60, "b": 12 * 60, "c": 15 * 60}
    reverse = {"c": 9 * 60, "b": 12 * 60, "a": 15 * 60}
    crossing = {"a": 9 * 60, "c": 12 * 60, "b": 15 * 60}

    assert _status(_snapshot(sites, forward)) in (cp_model.FEASIBLE, cp_model.OPTIMAL)
    assert _status(_snapshot(sites, reverse)) in (cp_model.FEASIBLE, cp_model.OPTIMAL)
    assert _status(_snapshot(sites, crossing)) == cp_model.INFEASIBLE


def test_weather_does_not_change_fixed_cluster_direction():
    sites = [_site("a", 116.400), _site("b", 116.410), _site("c", 116.420)]
    clear = FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=1,
            cities=("北京",),
            start_date="2026-12-09",
            musts=tuple(
                RequestedItem(rid=c.rid, name=c.name, poi_id=c.poi_id) for c in sites
            ),
        ),
        candidates=tuple(sites),
        source="synthetic-r91-geo-weather",
    )
    rainy = replace(
        clear,
        weather=tuple((c.poi_id, "2026-12-09", "暴雨") for c in sites),
    )

    def order(snapshot):
        sol = solve_snapshot(enrich(snapshot), budget_s=10.0, use_ladder=False)
        assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
        assert len(sol.items) == 3, sol.unplaced
        return tuple(it.cid for it in sorted(sol.items, key=lambda it: it.start_min))

    clear_order = order(clear)
    assert clear_order in (("a", "b", "c"), ("c", "b", "a"))
    assert order(rainy) == clear_order
