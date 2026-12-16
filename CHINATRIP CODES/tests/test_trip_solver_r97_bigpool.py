# -*- coding: utf-8 -*-
"""R97（2026-12-13 it-ecb072686a07）：大池覆盖层必须有真实搜索时间。

事故盘 73 候选 × 9 天 = 657 槽；默认搜索每次 Solve 先付 3-6 s presolve，
Q3 预算只剩 ~1 s 真搜索 → 覆盖层收一个「几乎全弃」的弱 incumbent；
solve() 将其等式锁死，R32 重解又从该弱解热启动，结果随机器负载在
39/19/18 个未排必去之间翻覆，手点的上海中心大厦 / 田子坊落单。

修复：大池（候选×天 > BIG_POOL_SLOTS）覆盖层改用 core 搜索 +
免 LP，dtime 下限 0.02/槽（封顶 5.0），墙钟下限 30 s（让 dtime
成为真正的闸）；覆盖层证优时 Solution.coverage_proven=True，
_recover_outcome 跳过必然无收益的 12 s 同额重解。

本模块用两档证据：
- 合成快照（155 / 144 槽）检查大/小池闸与求解器参数，秒级；
- 事故快照的字节级 fixture（ecb072686a07…）端到端确认两只手点
  都带时刻在场、覆盖层证优、R32 不重解。
fixture 为只读静态快照，绝不读写用户库。
"""

from __future__ import annotations

import os
import pickle
from types import SimpleNamespace

import pytest

from app.services.trip_solver import entry, live
from app.services.trip_solver.entry import ENGINE_CPSAT, solve_trip
from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.model.c01_c04 import build_model
from app.services.trip_solver.model.solve import (
    BIG_POOL_COVERAGE_DET_CAP,
    BIG_POOL_COVERAGE_WALL_FLOOR_S,
    BIG_POOL_SLOTS,
    SOLVE_WALL_SAFETY_S,
    big_pool_coverage_det,
    big_pool_slots,
    solve_snapshot,
)
from app.services.trip_solver.types import (
    CandidateItem,
    FactSnapshot,
    RequestedItem,
    TripRequest,
)

_FIXTURE = os.path.join(
    os.path.dirname(__file__), "fixtures", "it_ecb072686a07_snapshot.pkl"
)
_FOCUS = ("上海中心大厦", "田子坊")


@pytest.fixture(scope="module")
def reported_snapshot():
    with open(_FIXTURE, "rb") as fh:
        return pickle.load(fh)


def _site(cid: str, i: int) -> CandidateItem:
    return CandidateItem(
        cid=cid,
        name=cid,
        poi_id=f"poi-{cid}",
        kind="requested",
        rid=f"rid-{cid}",
        category="attraction",
        tier=1,
        lon=121.49 + (i % 7) * 0.004,
        lat=31.23 + (i % 5) * 0.004,
        opening_hours="08:00-22:00",
        suggested_duration_min=60,
        city="上海",
    )


def _snapshot(n: int, days: int) -> FactSnapshot:
    cands = [_site(f"s{i}", i) for i in range(n)]
    return FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=days,
            cities=("上海",),
            start_date="2026-12-14",
            musts=tuple(
                RequestedItem(rid=c.rid, name=c.name, poi_id=c.poi_id)
                for c in cands[:3]
            ),
        ),
        candidates=tuple(cands),
    )


def _solve_calls(monkeypatch):
    """Spy on every CpSolver.Solve; record the parameters active at Solve time."""
    from ortools.sat.python import cp_model

    seen: list[dict] = []
    real_init = cp_model.CpSolver.__init__

    def _spy_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        params = self.parameters
        orig_solve = self.Solve

        def _wrapped(model, *a, **k):
            seen.append(
                {
                    "linearization_level": params.linearization_level,
                    "optimize_with_core": params.optimize_with_core,
                    "max_deterministic_time": params.max_deterministic_time,
                    "max_time_in_seconds": params.max_time_in_seconds,
                }
            )
            return orig_solve(model, *a, **k)

        self.Solve = _wrapped

    monkeypatch.setattr(cp_model.CpSolver, "__init__", _spy_init)
    return seen


def test_big_pool_threshold_and_det_floor():
    assert BIG_POOL_SLOTS == 150
    assert big_pool_coverage_det(0) == 0.0
    assert big_pool_coverage_det(150) == 3.0
    assert big_pool_coverage_det(657) == BIG_POOL_COVERAGE_DET_CAP
    assert big_pool_coverage_det(10_000) == BIG_POOL_COVERAGE_DET_CAP


def test_big_pool_coverage_uses_core_search(monkeypatch):
    """155 槽（>150）：覆盖层首 Solve 走 core 搜索，dtime/墙钟有下限。"""
    enr = enrich(_snapshot(31, 5))
    bundle = build_model(enr)
    assert big_pool_slots(enr, bundle) == 155 > BIG_POOL_SLOTS
    seen = _solve_calls(monkeypatch)

    solve_snapshot(enr, budget_s=3.0, use_ladder=False)

    assert seen, "solver never ran"
    first = seen[0]  # use_ladder=False → 首个 Solve 即覆盖层
    assert first["linearization_level"] == 0
    assert first["optimize_with_core"] is True
    assert first["max_deterministic_time"] >= big_pool_coverage_det(155)
    assert first["max_time_in_seconds"] >= BIG_POOL_COVERAGE_WALL_FLOOR_S


def test_small_pool_keeps_default_coverage_search(monkeypatch):
    """144 槽（<=150）：中小池口径零漂移，不得误开 core 搜索/墙钟下限。"""
    from ortools.sat.python import cp_model

    defaults = cp_model.CpSolver().parameters
    enr = enrich(_snapshot(24, 6))
    bundle = build_model(enr)
    assert big_pool_slots(enr, bundle) == 144 <= BIG_POOL_SLOTS
    seen = _solve_calls(monkeypatch)

    solve_snapshot(enr, budget_s=5.0, use_ladder=False)

    assert seen, "solver never ran"
    first = seen[0]
    assert first["linearization_level"] == defaults.linearization_level
    assert first["optimize_with_core"] == defaults.optimize_with_core


def test_coverage_proven_skips_r32_retry(monkeypatch):
    """覆盖层已证优 → 缺席必去是真排不下，12 s 同额重解不再触发。"""
    from app.services.itinerary.models import (
        DayPlan,
        GeoPoint,
        ItineraryPlan,
        VisitItem,
    )

    calls = []

    def fake_solve(snapshot, flag=None, budget_s=0, hint=None):
        calls.append(budget_s)
        raise AssertionError("proven coverage must not be re-solved")

    monkeypatch.setattr(entry, "solve_trip", fake_solve)
    snap = _snapshot(2, 1)
    visit = VisitItem(
        item_id="c1",
        name="c1",
        category="sight",
        city="上海",
        day=1,
        duration_minutes=90,
        location=GeoPoint(lon=121.4, lat=31.2),
    )
    first = SimpleNamespace(
        engine=ENGINE_CPSAT,
        plan=ItineraryPlan(
            itinerary_id="t97",
            cities=["上海"],
            days=[DayPlan(day=1, base_city="上海", items=[visit])],
        ),
        solution=SimpleNamespace(
            coverage_proven=True, items=[SimpleNamespace(cid="c1")]
        ),
    )

    out = live._recover_outcome(snap, first, budget_s=3.0)

    assert out is first
    assert calls == []


def test_reported_snapshot_seats_handpicks_and_proves_coverage(
    reported_snapshot, monkeypatch
):
    """事故快照端到端：两只手点有时刻在场，覆盖证优，R32 不重解。"""
    enr = enrich(reported_snapshot)
    bundle = build_model(enr)
    assert big_pool_slots(enr, bundle) == 657 > BIG_POOL_SLOTS

    outcome = solve_trip(reported_snapshot, flag=ENGINE_CPSAT, budget_s=3.0)
    assert outcome.solution.coverage_proven is True, outcome.solution.status

    # R32 重解必须被跳过（同额重解只会从弱 incumbent 热启动、越解越差）。
    calls = []

    def fake_solve(snapshot, flag=None, budget_s=0, hint=None):
        calls.append(budget_s)
        raise AssertionError("coverage proven → retry must be skipped")

    monkeypatch.setattr(entry, "solve_trip", fake_solve)
    recovered = live._recover_outcome(reported_snapshot, outcome, budget_s=3.0)
    assert recovered is outcome
    assert calls == []

    by_name = {}
    for day in recovered.plan.days:
        for item in day.items:
            name = getattr(item, "name", None)
            if name in _FOCUS:
                by_name[name] = getattr(item, "start_time", None)
    for name in _FOCUS:
        assert name in by_name, (name, recovered.plan.unarranged_musts)
        assert by_name[name] is not None, name

    placed_rids = {
        c.rid
        for c in reported_snapshot.candidates
        if getattr(c, "rid", None)
        for it in outcome.solution.items
        if it.cid == c.cid
    }
    missing = [
        r.name for r in reported_snapshot.request.musts if r.rid not in placed_rids
    ]
    assert len(missing) <= 10, missing  # 6 真排不下 + 装配层让位余量
    for name in _FOCUS:
        assert name not in missing
        assert name not in (recovered.plan.unarranged_musts or [])


def test_production_default_path_has_no_total_wall_budget():
    """2026-12-13 用户令：生产默认路径不设总预算（原 5.5+tier2≈6.8s 墙帽已取消）。

    池>20 且未显式传 tier_det/tier2_det 时，墙钟预算抬到安全兜底
    SOLVE_WALL_SAFETY_S，搜索量仍由各层 dtime 定档；披露明说「不设总求解预算」。
    """
    sol = solve_snapshot(enrich(_snapshot(31, 5)), budget_s=3.0, use_ladder=False)
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
    assert sol.budget_used_ms >= int(SOLVE_WALL_SAFETY_S * 1000), sol.budget_used_ms
    assert any("不设总求解预算" in d for d in (sol.disclosures or [])), sol.disclosures


def test_explicit_tier_budget_keeps_old_formula():
    """显式定标路径（chunked 分块等）尊重调用方预算口径，不吃安全兜底。

    分块的墙帽是其确定性契约的一部分（chunked.py 拒绝墙截断块）；旧公式
    max(budget, 5.5+tier2-0.5) 对显式调用方保持不变。
    """
    sol = solve_snapshot(
        enrich(_snapshot(31, 5)),
        budget_s=6.0,
        use_ladder=False,
        tier_det=0.5,
        tier2_det=0.5,
    )
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
    assert sol.budget_used_ms == 6000, sol.budget_used_ms
    assert any("按 Q3 披露放宽至" in d for d in (sol.disclosures or [])), (
        sol.disclosures
    )
