# -*- coding: utf-8 -*-
"""A-5 分块可行性实证探针（2026-12-03，只读）。

问题：清单说「按日窗分解求解」让 9 天 ≤60s。但目标层 coverage/preference/
travel/makespan/remote_first 都是全局项（objectives.py:build_objectives），
按天切块独立求解会破坏词典序语义。本探针实测：
  ① 9 天完整求解基线（wall / status / objective_values / 逐天景点数）
  ② 9 天分 3 块（每块 3 天、候选按 cid 哈希归日）独立求解后拼接，
     对比 objective_values 是否口径可比（预期：不可比 = 分块退化证据）

用法：TRIP_SOLVER=cpsat .venv/Scripts/python.exe ops/_a5_chunk_feasibility.py
"""

from __future__ import annotations

import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.live import snapshot_from_request
from app.services.trip_solver.model.solve import solve_snapshot
from app.services.trip_solver.shadow.replay import SnapshotStore
from app.services.trip_solver.types import CandidateItem

BUDGET_S = 45.0
TIER = 4.0  # 现行档


def _pool(n: int, cities: list[str]) -> list[CandidateItem]:
    out = []
    per = n // len(cities)
    for ci, city in enumerate(cities):
        lon = 116.40 if ci == 0 else (121.47 if ci == 1 else 104.06)
        lat = 39.90 if ci == 0 else (31.23 if ci == 1 else 30.66)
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
                    lon=lon + (i % 6) * 0.01,
                    lat=lat + (i % 6) * 0.01,
                    opening_hours="09:00-18:00",
                    suggested_duration_min=90 + (k % 3) * 30,
                    city=city,
                )
            )
    return out


def _snapshot(days: int, pool: list[CandidateItem]):
    return snapshot_from_request(
        cities=["北京"], days=days, start_date="2026-12-03", musts=[], store=SnapshotStore(pool)
    )


def _summarize(tag: str, sol, wall: float):
    obj = ", ".join(f"{k}={v}" for k, v in sorted(sol.objective_values.items()))
    per_day = defaultdict(int)
    for it in sol.items:
        if (it.kind or "") not in ("food", "hotel"):
            per_day[it.day] += 1
    days = sorted(per_day)
    sig = [per_day[d] for d in days]
    print(
        f"{tag:<22} wall={wall:6.2f}s status={sol.status:<9} items={len(sol.items):>3} "
        f"unplaced={len(sol.unplaced):>2} days={days} per_day={sig} objs[{obj}]"
    )
    return sig


def main():
    pool = _pool(45, ["北京"])  # 9 天 × 5 候选/天
    print(f"=== 9 天 / {len(pool)} 池 ===")

    # ① 完整求解基线
    snap = _snapshot(9, pool)
    e = enrich(snap)
    t0 = time.perf_counter()
    sol = solve_snapshot(e, budget_s=BUDGET_S, tier_det=TIER, tier2_det=TIER)
    _summarize("full-9d", sol, time.perf_counter() - t0)

    # ② 分 3 块：每块 3 天。候选按 cid 数字模态 3 归块（模拟按日窗切池）。
    #    9 天总候选 45，每块 15 候选跑 3 天，tier 仍 4.0。
    chunk_wall = 0.0
    chunk_objs = defaultdict(int)
    chunk_per_day = {}
    for c in range(3):
        sub_pool = [x for x in pool if int(x.cid[1:]) % 3 == c]
        sub_days = 3
        sub_snap = _snapshot(sub_days, sub_pool)
        sub_e = enrich(sub_snap)
        t0 = time.perf_counter()
        sub_sol = solve_snapshot(
            sub_e, budget_s=BUDGET_S, tier_det=TIER, tier2_det=TIER
        )
        w = time.perf_counter() - t0
        chunk_wall += w
        for k, v in sub_sol.objective_values.items():
            chunk_objs[k] += v
        sig = _summarize(f"chunk{c}-3d", sub_sol, w)
        # 拼接：块内 day 1-3 映射到全局 day 3c+1..3c+3
        for i, n in enumerate(sig):
            chunk_per_day[3 * c + i + 1] = n

    print(f"{'chunk-total':<22} wall={chunk_wall:6.2f}s objs[{', '.join(f'{k}={v}' for k,v in sorted(chunk_objs.items()))}]")
    print(
        f"{'chunk per_day':<22} days={sorted(chunk_per_day)} "
        f"sig={[chunk_per_day[d] for d in sorted(chunk_per_day)]}"
    )
    print("\n判定：objective_values 分层口径若与 full-9d 不同（尤其 coverage/preference 总量级），")
    print("      说明分块后全局目标被破坏——词典序最优性无法保证，分块 ≠ 等价加速。")


if __name__ == "__main__":
    main()
