"""C-26（2026-12-08）：同 geo_cluster = 同一天，硬约束回归。

用户实录 it-376f6fa5fa0f：南京东路步行街 (D7) 与上海博物馆 (D9)
相距约 1.15km、同属 `geo_cluster=上海#0`，却因同日 4 个必去点占满
而被拆到两天。C-26 把「同簇同日」从 objectives 软奖励升级为硬约束；
末级 slack 可带披露放松。
"""

from __future__ import annotations

from ortools.sat.python import cp_model

from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.model.c01_c04 import build_model
from app.services.trip_solver.model.slack import (
    LADDER_STEP_NAMES,
    SlackFlags,
    slack_disclosures,
)
from app.services.trip_solver.types import (
    CandidateItem,
    FactSnapshot,
    FixedPin,
    RequestedItem,
    TripRequest,
)


def _snap(*, cluster_a: str = "上海#0", cluster_b: str = "上海#0"):
    c1 = CandidateItem(
        cid="c1",
        name="南京东路步行街",
        kind="requested",
        rid="r1",
        category="attraction",
        city="上海",
        lon=121.4823,
        lat=31.2367,
        opening_hours="09:00-20:00",
        suggested_duration_min=90,
        geo_cluster=cluster_a,
    )
    c2 = CandidateItem(
        cid="c2",
        name="上海博物馆",
        kind="requested",
        rid="r2",
        category="museum",
        city="上海",
        lon=121.4756,
        lat=31.2283,
        opening_hours="09:00-17:00",
        suggested_duration_min=90,
        geo_cluster=cluster_b,
    )
    return FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=2,
            cities=("上海",),
            musts=(
                RequestedItem(rid="r1", name="南京东路步行街", importance=3),
                RequestedItem(rid="r2", name="上海博物馆", importance=3),
            ),
            pins=(
                FixedPin(rid="r1", day=1, start_min=600, cid="c1"),
                FixedPin(rid="r2", day=2, start_min=600, cid="c2"),
            ),
        ),
        candidates=(c1, c2),
        source="synthetic",
    )


def _solve(flags: SlackFlags | None = None):
    bundle = build_model(enrich(_snap()), flags)
    solver = cp_model.CpSolver()
    return solver.Solve(bundle.model), bundle


def test_c26_same_cluster_split_pins_are_infeasible():
    status, _ = _solve()
    assert status == cp_model.INFEASIBLE


def test_c26_other_cluster_split_pins_stay_feasible():
    bundle = build_model(
        enrich(_snap(cluster_b="上海#1")),
    )
    assert cp_model.CpSolver().Solve(bundle.model) in (
        cp_model.OPTIMAL,
        cp_model.FEASIBLE,
    )


def test_c26_relaxed_rung_restores_feasibility_and_discloses():
    status, _ = _solve(SlackFlags(relax_geo_cluster=True))
    assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    assert LADDER_STEP_NAMES[-1] == "relax_geo_cluster"
    assert "同片区" in slack_disclosures(SlackFlags(relax_geo_cluster=True))[0]


def _oversized_snap(*, days=2, with_optional=False):
    cands = [
        CandidateItem(
            cid="m%d" % i,
            name="必去%d" % i,
            kind="requested",
            rid="r%d" % i,
            category="attraction",
            city="上海",
            lon=121.48 + i * 0.001,
            lat=31.23 + i * 0.001,
            opening_hours="09:00-18:00",
            suggested_duration_min=60,
            geo_cluster="上海#big",
            site_rank=40,
            quality=float(i),
        )
        for i in range(5 if days == 2 else 4)
    ]
    musts = tuple(
        RequestedItem(rid="r%d" % i, name="必去%d" % i) for i in range(len(cands))
    )
    wishes = ()
    if with_optional:
        cands.extend(
            [
                CandidateItem(
                    cid="wish",
                    name="愿望点",
                    kind="requested",
                    rid="w1",
                    category="attraction",
                    city="上海",
                    lon=121.481,
                    lat=31.231,
                    opening_hours="09:00-18:00",
                    suggested_duration_min=60,
                    geo_cluster="上海#big",
                ),
                CandidateItem(
                    cid="fill",
                    name="普通补点",
                    category="attraction",
                    city="上海",
                    lon=121.482,
                    lat=31.232,
                    opening_hours="09:00-18:00",
                    suggested_duration_min=60,
                    geo_cluster="上海#big",
                ),
            ]
        )
        wishes = (RequestedItem(rid="w1", name="愿望点", kind="wish"),)
    return FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=days,
            cities=("上海",),
            musts=musts,
            wishes=wishes,
            pins=(FixedPin(rid="r0", day=1, start_min=600, cid="m0"),),
        ),
        candidates=tuple(cands),
        source="synthetic",
    )


def test_c26_oversized_cluster_splits_without_dropping_musts():
    """5 个 MUST GO / 2 天 / 每日 4 点：拆两簇日，不再整簇豁免或丢必去。"""
    bundle = build_model(enrich(_oversized_snap()))
    bundle.model.Minimize(sum(bundle.unplaced.values()))
    solver = cp_model.CpSolver()
    status = solver.Solve(bundle.model)
    assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    placed_days = {
        cid: day
        for (cid, day), lit in bundle.presence.items()
        if cid.startswith("m") and solver.Value(lit)
    }
    assert len(placed_days) == 5
    assert len(set(placed_days.values())) == 2
    assert placed_days["m0"] == 1  # 明确 FixedPin 的日期不动；普通 PIN 仅防删除
    assert all(solver.Value(lit) == 0 for lit in bundle.unplaced.values())
    for day in (1, 2):
        assert sum(d == day for d in placed_days.values()) <= 4


def test_c26_full_days_drop_optional_before_must_go():
    """4 个 MUST GO 已占满唯一一天：wish/fill 不抬高簇日数并优先不排。"""
    from app.services.trip_solver.model.solve import solve_snapshot

    sol = solve_snapshot(enrich(_oversized_snap(days=1, with_optional=True)))
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
    placed = {it.cid for it in sol.items}
    assert {f"m{i}" for i in range(4)} <= placed
    assert "fill" not in placed
    assert "wish" not in placed
    assert {u["rid"] for u in sol.unplaced} == {"w1"}


def test_c26_single_member_cluster_adds_no_constraint():
    """整城单点簇 / solo 离群点不产生约束（C-26 不强迫 fill 入场）。"""
    baseline = build_model(enrich(_snap(cluster_b="上海#solo-c2"))).model.Proto()
    relaxed = build_model(
        enrich(_snap(cluster_b="上海#solo-c2")),
        SlackFlags(relax_geo_cluster=True),
    ).model.Proto()
    assert len(baseline.constraints) == len(relaxed.constraints)
