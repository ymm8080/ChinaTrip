# -*- coding: utf-8 -*-
"""A-5（2026-12-03）tier 档位离线扫描探针（只读，不改源码常量）。

现存实现：live.py 的 LIVE_ESCALATION_*（R80，仅 ≤5 天退化盘升级重解），
清单里的 chunked.py / CHUNK_TIER_DET / r83_chunk_debug.py 在本仓库不存在。
本探针直接打 solve_snapshot 的 tier_det/tier2_det 形参，扫 4 档，
记录 wall / status / unplaced / objective_values 逐层对比（质量退化主指标）。

用法：.venv/Scripts/python.exe ops/_a5_tier_sweep.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.model.solve import solve_snapshot
from app.services.trip_solver.shadow.replay import SnapshotStore
from app.services.trip_solver.types import CandidateItem
from app.services.trip_solver.live import snapshot_from_request

TIERS = (4.0, 2.0, 1.0, 0.5)
BUDGET_S = 45.0


def _pool(n: int, cities: list[str]) -> list[CandidateItem]:
    """构造确定性候选池：每城 n/len 个，tier 1/2/3 混排，带质量分。"""
    out = []
    per = n // len(cities)
    for ci, city in enumerate(cities):
        base_lon = 116.40 if ci == 0 else (121.47 if ci == 1 else 104.06)
        base_lat = 39.90 if ci == 0 else (31.23 if ci == 1 else 30.66)
        for i in range(per):
            k = ci * per + i
            out.append(
                CandidateItem(
                    cid=f"p{k}",
                    name=f"{city}景点{k}",
                    poi_id=f"poi_{city}_{k}",
                    kind="fill",
                    category="sight",
                    tier=(k % 3) + 1,
                    quality=1.0 - (k % 5) * 0.05,
                    lon=base_lon + (i % 5) * 0.01,
                    lat=base_lat + (i % 5) * 0.01,
                    opening_hours="09:00-18:00",
                    suggested_duration_min=90 + (k % 3) * 30,
                    city=city,
                )
            )
    return out


def _cases():
    return [
        ("北京5天/40池", ["北京"], 5, _pool(40, ["北京"])),
        ("上海5天/20池", ["上海"], 5, _pool(20, ["上海"])),
        ("双城5天/40池", ["北京", "上海"], 5, _pool(40, ["北京", "上海"])),
    ]


def main():
    for name, cities, days, pool in _cases():
        store = SnapshotStore(pool)
        snap = snapshot_from_request(
            cities=cities,
            days=days,
            start_date="2026-12-03",
            musts=[],
            store=store,
        )
        enriched = enrich(snap)
        print(f"\n=== {name} | 候选={len(pool)} ===")
        for tier in TIERS:
            t0 = time.perf_counter()
            sol = solve_snapshot(
                enriched,
                budget_s=BUDGET_S,
                tier_det=tier,
                tier2_det=tier,
            )
            wall = time.perf_counter() - t0
            objs = ", ".join(
                f"{k}={v}" for k, v in sorted(sol.objective_values.items())
            )
            sights = sum(
                1 for it in sol.items if (it.kind or "") not in ("food", "hotel")
            )
            print(
                f"tier={tier:<4} wall={wall:6.2f}s status={sol.status:<9} "
                f"items={len(sol.items):>3} sights={sights:>3} "
                f"unplaced={len(sol.unplaced):>3} objs[{objs}]"
            )


if __name__ == "__main__":
    main()
