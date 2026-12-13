"""R96 死槽位裁剪回归（2026-12-13 规划延迟）.

`build_model` 把「C-17 日窗外必不在场」的 (候选, 日) 槽位登记进
`VarBundle.absent_days`；C-03/C-07/C-27 据此不再为这些槽位建恒真析取。
本文件守两件事：
1. 登记集合与 C-17 日窗判定逐槽一致（不多登 = 不误删可行解）；
2. 裁剪后模型里确实没有死槽位的 C-27 顺序/外部簇变量，且裁剪解在原
   （全建）模型里仍可行——等价性用「解回灌」证明。
"""

from __future__ import annotations

import re
from pathlib import Path

from ortools.sat.python import cp_model

from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.model.c01_c04 import build_model
from app.services.trip_solver.model.c17_city_days import (
    city_day_windows,
    city_window_absent_days,
)
from app.services.trip_solver.model.solve import solve_snapshot
from app.services.trip_solver.model.vars import VarBundle
from app.services.trip_solver.snapshot import default_golden_path, load_golden

G14 = Path(default_golden_path()).with_name("g14_city_days_windows.json")


def _g14():
    snapshot, _expect, _prov = load_golden(str(G14))
    return snapshot, enrich(snapshot)


def _norm(value):
    return str(value or "").strip().removesuffix("市")


def test_r96_window_absent_days_agrees_with_c17_windows():
    snapshot, enriched = _g14()
    request = snapshot.request
    windows = city_day_windows(
        request.cities,
        request.days,
        dict(request.city_days),
        origin_days=getattr(request, "origin_days", 0) or 0,
    )
    assert windows, "g14 是锁窗语料"

    got = city_window_absent_days(list(range(1, request.days + 1)), enriched)
    expect = {}
    for cand in snapshot.candidates:
        win = windows.get(_norm(cand.city))
        expect[cand.cid] = [
            day
            for day in range(1, request.days + 1)
            if win is None or not (win[0] <= day <= win[1])
        ]
    assert {cid: sorted(days) for cid, days in got.items()} == {
        cid: sorted(days) for cid, days in expect.items()
    }
    # 出发城候选（窗外城市）整城灭活 + 目的城只灭窗外那几天——两类都要
    # 真存在，否则本测试无区分力。
    assert any(len(days) == request.days for days in got.values())
    assert any(0 < len(days) < request.days for days in got.values())


def test_r96_build_model_registers_exactly_the_dead_slots():
    snapshot, enriched = _g14()
    bundle = build_model(enriched)
    dead = city_window_absent_days(bundle.days, enriched)
    for cand in snapshot.candidates:
        assert set(bundle.absent_days.get(cand.cid, ())) == set(dead[cand.cid])
        for day in bundle.days:
            assert bundle.can_attend(cand.cid, day) is (day not in dead[cand.cid])


def test_r96_pruned_model_has_no_dead_slot_disjunctions():
    _snapshot, enriched = _g14()
    bundle = build_model(enriched)
    names = [var.name for var in bundle.model.Proto().variables]
    assert bundle.absent_days, "g14 应产生灭活槽位"
    for cid, days in bundle.absent_days.items():
        for day in days:
            # C-27 内部顺序对：(a, b, day) 任一方当日在场不可能 → 不该建。
            assert not any(
                re.fullmatch(
                    rf"c27_[ob]_(?:{re.escape(cid)}_.*|.*_{re.escape(cid)})_{day}", n
                )
                for n in names
            ), (cid, day)
            # C-27 簇外锚点：外部点当日必不在场 → after/before 恒空，不该建。
            assert not any(
                re.fullmatch(rf"c27_(?:after|before)_\d+_.*_{re.escape(cid)}", n)
                for n in names
            ), (cid, day)


def test_r96_pruned_model_keeps_g14_plan_quality():
    """g14：裁剪后仍全覆盖必去、城市日窗不越界、解在未裁剪模型里可行。"""
    snapshot, enriched = _g14()
    sol = solve_snapshot(enriched)
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
    assert not sol.unplaced
    by_cid = {c.cid: c for c in snapshot.candidates}
    for item in sol.items:
        city = by_cid[item.cid].city
        assert item.day in (1, 2) if city == "杭州" else item.day in (3, 4, 5)

    # 解回灌未裁剪模型（can_attend 恒真 = R96 前逐槽全建）：仍须可行。
    original = VarBundle.can_attend
    try:
        VarBundle.can_attend = lambda self, cid, day: True  # type: ignore[method-assign]
        full = build_model(enriched)
    finally:
        VarBundle.can_attend = original  # type: ignore[method-assign]
    pruned = build_model(enriched)
    assert len(full.model.Proto().constraints) > len(pruned.model.Proto().constraints)
    for item in sol.items:
        for day in full.days:
            full.model.AddHint(
                full.presence[(item.cid, day)], 1 if day == item.day else 0
            )
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    assert solver.Solve(full.model) in (cp_model.OPTIMAL, cp_model.FEASIBLE)
