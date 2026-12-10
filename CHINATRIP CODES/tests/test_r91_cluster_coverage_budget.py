# -*- coding: utf-8 -*-
"""R91b：多成员地理簇大池下，覆盖层搜索预算按簇数放大，避免 C-27 UNKNOWN 回落。"""

from __future__ import annotations

from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.model.c01_c04 import build_model
from app.services.trip_solver.types import (
    CandidateItem,
    FactSnapshot,
    RequestedItem,
    TripRequest,
)


def _site(cid: str, lon: float, lat: float, cluster: str) -> CandidateItem:
    return CandidateItem(
        cid=cid,
        name=cid,
        poi_id=f"poi-{cid}",
        kind="requested",
        rid=f"rid-{cid}",
        category="attraction",
        tier=1,
        lon=lon,
        lat=lat,
        opening_hours="08:00-22:00",
        suggested_duration_min=60,
        city="上海",
        geo_cluster=cluster,
    )


def test_multi_cluster_count_recorded_on_bundle():
    cands = [
        _site("a", 121.500, 31.240, "上海#0"),
        _site("b", 121.505, 31.233, "上海#0"),
        _site("c", 121.490, 31.227, "上海#1"),
        _site("d", 121.492, 31.228, "上海#1"),
        _site("solo", 121.660, 31.144, "上海#2"),
    ]
    snap = FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=2,
            cities=("上海",),
            start_date="2026-12-14",
            musts=tuple(
                RequestedItem(rid=c.rid, name=c.name, poi_id=c.poi_id) for c in cands
            ),
        ),
        candidates=tuple(cands),
    )
    bundle = build_model(enrich(snap))
    assert bundle.multi_geo_clusters == 2


def test_cluster_direction_survives_interleaved_outside_candidate():
    # 东方明珠/上海中心同簇（~0.6km），豫园/静安寺簇外；任何日序下簇内必须连续。
    cands = [
        _site("pearl", 121.49916793073488, 31.23967160656675, "上海#3"),
        _site("tower", 121.50532677769529, 31.233554712730744, "上海#3"),
        _site("yuyuan", 121.49130772408093, 31.227127380085307, "上海#4"),
        _site("jingan", 121.44532542297756, 31.223495051556572, "上海#0"),
    ]
    snap = FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=2,
            cities=("上海",),
            start_date="2026-12-14",
            musts=tuple(
                RequestedItem(rid=c.rid, name=c.name, poi_id=c.poi_id) for c in cands
            ),
        ),
        candidates=tuple(cands),
    )
    from app.services.trip_solver.model.solve import solve_snapshot

    sol = solve_snapshot(enrich(snap), budget_s=10.0, use_ladder=False)
    assert sol.status in ("OPTIMAL", "FEASIBLE")
    for day in (1, 2):
        on_day = [it.cid for it in sol.items if it.day == day]
        if "pearl" in on_day and "tower" in on_day:
            assert abs(on_day.index("pearl") - on_day.index("tower")) == 1, on_day


def test_large_pool_cluster_coverage_budget_scales_with_clusters(monkeypatch):
    """大池（>20）且有多成员簇时，首层覆盖 dtime 抬到 min(3.0, 0.35*n)。"""
    from ortools.sat.python import cp_model

    cands = [
        _site(f"s{i}", 121.49 + i * 0.004, 31.23 + (i % 3) * 0.004, f"上海#{i // 2}")
        for i in range(24)
    ]
    snap = FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=6,
            cities=("上海",),
            start_date="2026-12-14",
            musts=tuple(
                RequestedItem(rid=c.rid, name=c.name, poi_id=c.poi_id)
                for c in cands[:6]
            ),
        ),
        candidates=tuple(cands),
    )
    enr = enrich(snap)
    seen: list[float] = []
    real_init = cp_model.CpSolver.__init__

    def _spy_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        params = self.parameters
        orig_solve = self.Solve

        def _wrapped(model, *a, **k):
            seen.append(params.max_deterministic_time)
            return orig_solve(model, *a, **k)

        self.Solve = _wrapped

    monkeypatch.setattr(cp_model.CpSolver, "__init__", _spy_init)
    from app.services.trip_solver.model.solve import solve_snapshot

    sol = solve_snapshot(enr, budget_s=5.0, use_ladder=False)
    assert sol.status in ("OPTIMAL", "FEASIBLE", "UNKNOWN")
    assert seen, "solver never ran"
    # 首个 solve 可能是 k=0 阶梯探针（0.1），覆盖层首层必须是放大后的 3.0
    assert 3.0 in seen, seen
