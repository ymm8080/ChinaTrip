"""R98（2026-12-13 it-ecb072686a07）：日内观光顺序服从优先级。

规则：当日顺序可自由时，最高优先级（site_rank 梯）在前、晨间单点槽
（C-12c）归最高优先级，开放街区（无窗/全天窗）与 evening/sunset
夜属性殿后。词典序插入点在 preference 与 travel 之间；层级截断时
冻结分日打磨（_polish_priority_order）复用同一目标，覆盖集不变。

夹具直接构造 dataclass（snapshot_from_dict 不透传 site_rank /
rating_count 两键）。
"""

from __future__ import annotations

from ortools.sat.python import cp_model

from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.model.c01_c04 import build_model
from app.services.trip_solver.model.objectives import build_objectives
from app.services.trip_solver.model.priority_order import (
    build_violation_terms,
    evaluate_linear,
    is_late_sight,
    ordering_keys,
)
from app.services.trip_solver.model.solve import (
    _polish_priority_order,
    canonical_solution,
    solve_snapshot,
)
from app.services.trip_solver.types import (
    CandidateItem,
    FactSnapshot,
    RequestedItem,
    TripRequest,
)


def _cand(
    cid: str,
    *,
    rid: str | None = None,
    site_rank: int = 40,
    quality=None,
    rating_count=None,
    hours: str | None = "08:00-20:00",
    bvt: str = "any",
    duration: int = 60,
    category: str = "attraction",
    city: str = "北京",
):
    return CandidateItem(
        cid=cid,
        name=cid,
        poi_id=f"p-{cid}",
        kind="requested" if rid else "fill",
        rid=rid,
        category=category,
        tier=None,
        quality=quality,
        site_rank=site_rank,
        rating_count=rating_count,
        opening_hours=hours,
        best_visit_time=bvt,
        suggested_duration_min=duration,
        city=city,
    )


def _snap(candidates, *, musts=(), wishes=(), days=1):
    def _req(rid, kind):
        return RequestedItem(rid=rid, name=rid, poi_id=f"p-{rid}", kind=kind)

    return FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=days,
            cities=("北京",),
            musts=tuple(_req(r, "must") for r in musts),
            wishes=tuple(_req(r, "wish") for r in wishes),
        ),
        candidates=tuple(candidates),
        source="synthetic-r98",
    )


def _starts(sol):
    return {it.cid: (it.day, it.start_min) for it in sol.items}


# ---------- 键口径：late 判定与优先级梯 ----------


def test_is_late_sight_open_form_and_evening():
    assert is_late_sight(_cand("a", hours=None))
    assert is_late_sight(_cand("b", hours="周一至周日 00:00-24:00"))
    assert is_late_sight(_cand("c", hours="全年全天开放"))
    assert is_late_sight(_cand("d", bvt="evening"))
    assert is_late_sight(_cand("e", bvt="sunset"))
    assert not is_late_sight(_cand("f", hours="08:00-20:00"))
    assert not is_late_sight(_cand("g", hours="08:00-20:00", bvt="morning"))
    assert not is_late_sight(_cand("h", hours="06:30-22:00"))  # 开>06:00 不算全天窗


def test_ordering_keys_rank_ladder_and_weights():
    snap = _snap(
        [
            _cand("low_rank", rid="r-low", site_rank=40, quality=99),
            _cand("top_rank", rid="r-top", site_rank=0, quality=10),
            _cand("mid_q", rid="r-mid", site_rank=10, quality=90),
            _cand("fill_top", site_rank=0, quality=99),  # 填充：请求之后
        ],
        musts=("r-low", "r-top", "r-mid"),  # 清单序故意与名录秩相反
    )
    keys = ordering_keys(snap)
    assert keys["top_rank"][1] == 0  # rank 0 先于 rank 40（清单序不推翻名录梯）
    assert keys["mid_q"][1] == 1
    assert keys["low_rank"][1] == 2
    assert keys["fill_top"][1] == 3  # 自动填充永远殿后于用户点
    weights = [keys[c][2] for c in ("top_rank", "mid_q", "low_rank", "fill_top")]
    assert weights == [8, 4, 2, 1]  # 严格超递增


def test_ordering_keys_quality_and_rating_tiebreaks():
    snap = _snap(
        [
            _cand("q_low", rid="r-1", site_rank=10, quality=50, rating_count=9999),
            _cand("q_high", rid="r-2", site_rank=10, quality=80, rating_count=1),
            _cand("rc_high", rid="r-3", site_rank=10, quality=80, rating_count=500),
        ],
        musts=("r-1", "r-2", "r-3"),
    )
    keys = ordering_keys(snap)
    assert keys["rc_high"][1] < keys["q_high"][1] < keys["q_low"][1]


def test_ordering_keys_late_group_last_regardless_of_rank():
    snap = _snap(
        [
            _cand("evening_top", rid="r-e", site_rank=0, bvt="evening"),
            _cand("open_block", rid="r-o", site_rank=10, hours=None),
            _cand("plain_low", rid="r-p", site_rank=40),
        ],
        musts=("r-e", "r-o", "r-p"),
    )
    keys = ordering_keys(snap)
    assert keys["plain_low"][:2] == (0, 0)
    assert keys["evening_top"][0] == 1 and keys["open_block"][0] == 1
    assert keys["evening_top"][1] == 1  # late 组内仍按 rank 梯


def test_ordering_keys_excludes_non_sights():
    snap = _snap(
        [
            _cand("sight", rid="r-s"),
            _cand("food1", category="food", hours=None),
            _cand("show1", category="entertainment", bvt="show"),
            _cand("hotel1", category="hotel"),
        ],
        musts=("r-s",),
    )
    keys = ordering_keys(snap)
    assert set(keys) == {"sight"}


# ---------- 主梯：插入位置与端到端顺序 ----------


def test_priority_tier_sits_between_preference_and_travel():
    snap = _snap(
        [_cand("a", rid="r-a"), _cand("b", rid="r-b")],
        musts=("r-a", "r-b"),
    )
    enriched = enrich(snap)
    bundle = build_model(enriched)
    names = [t.name for t in build_objectives(bundle, enriched)]
    assert (
        names.index("preference")
        < names.index("priority_order")
        < names.index("travel")
    )


def test_priority_tier_absent_for_single_sight():
    snap = _snap([_cand("only", rid="r-only")], musts=("r-only",))
    enriched = enrich(snap)
    bundle = build_model(enriched)
    names = [t.name for t in build_objectives(bundle, enriched)]
    assert "priority_order" not in names


def _three_sight_snap():
    return _snap(
        [
            _cand("b_low", rid="r-b", site_rank=40, quality=90),
            _cand("c_open", rid="r-c", site_rank=10, quality=99, hours=None),
            _cand("a_top", rid="r-a", site_rank=0, quality=10),
        ],
        musts=("r-b", "r-c", "r-a"),
    )


def test_main_ladder_top_rank_morning_open_block_last():
    sol = solve_snapshot(enrich(_three_sight_snap()))
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
    starts = _starts(sol)
    assert set(starts) == {"a_top", "b_low", "c_open"}  # 覆盖不丢
    assert starts["a_top"][1] < starts["b_low"][1] < starts["c_open"][1]
    assert starts["a_top"][1] < 12 * 60  # 晨间单点槽归最高优先级
    assert sol.objective_values["priority_order"] == 0


def test_c12c_inactive_hard_gate_gone_soft_mirror_only():
    """R100 方案 B：C-12c 硬闸停用（模型无 am_ 字面量），但窗口逼迫
    双晨点时仍可双双排上午（硬闸在时第二点必被拒）；晨间超点只吃
    preference 软罚（镜像 scorer -12）。"""
    snap = _snap(
        [
            _cand("am_a", rid="r-aa", hours="08:00-11:30"),
            _cand("am_b", rid="r-ab", hours="08:00-11:30"),
        ],
        musts=("r-aa", "r-ab"),
    )
    enriched = enrich(snap)
    bundle = build_model(enriched)
    var_names = [v.name for v in bundle.model.Proto().variables]
    assert not any(n.startswith("am_") for n in var_names)  # C-12c 字面量已不存在
    sol = solve_snapshot(enriched)
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
    starts = _starts(sol)
    assert set(starts) == {"am_a", "am_b"}  # 两点都在（硬闸在则必弃其一）
    assert all(st < 12 * 60 for _d, st in starts.values())


def test_determinism_same_snapshot_same_plan():
    snap = _three_sight_snap()
    first = solve_snapshot(enrich(snap))
    second = solve_snapshot(enrich(snap))
    assert canonical_solution(first) == canonical_solution(second)


# ---------- 截断打磨：冻结分日、覆盖不变、逆序严格减少 ----------


def test_polish_reorders_inverted_incumbent_without_coverage_loss():
    snap = _three_sight_snap()
    enriched = enrich(snap)
    bundle = build_model(enriched)
    tiers = {t.name: t for t in build_objectives(bundle, enriched)}
    terms, _bound = build_violation_terms(bundle, snap)
    viol_expr = sum(terms)

    # 故意构造逆序 incumbent：覆盖优先，其次把 rank0 顶到最晚、低优放上午。
    bundle.model.Minimize(
        100000 * tiers["coverage"].expression
        - bundle.start[("a_top", 1)]
        + bundle.start[("b_low", 1)]
    )
    incumbent = cp_model.CpSolver()
    incumbent.parameters.num_workers = 1
    incumbent.parameters.random_seed = 7
    incumbent.parameters.max_deterministic_time = 1.0
    incumbent.parameters.max_time_in_seconds = 30.0
    status = incumbent.Solve(bundle.model)
    assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    assert incumbent.Value(bundle.start[("b_low", 1)]) < incumbent.Value(
        bundle.start[("a_top", 1)]
    ), "前置条件：incumbent 必须逆序"
    inc_viol = evaluate_linear(incumbent, viol_expr)
    assert inc_viol > 0
    inc_placed = {
        (cid, d)
        for cid, d in bundle.cid_day_list
        if incumbent.Value(bundle.presence[(cid, d)])
    }

    polished = _polish_priority_order(
        bundle, enriched, tiers["preference"], incumbent, wall_s=10.0
    )
    assert polished is not None
    solver, _status, pol_viol = polished
    assert pol_viol < inc_viol
    pol_placed = {
        (cid, d)
        for cid, d in bundle.cid_day_list
        if solver.Value(bundle.presence[(cid, d)])
    }
    assert pol_placed == inc_placed  # 覆盖集逐字不变
    for cid in {c for c, _d in inc_placed}:
        # 不缩时：打磨后时长不得短于 incumbent（可增长至典型值）。
        assert solver.Value(bundle.dur[cid]) >= incumbent.Value(bundle.dur[cid])
    assert solver.Value(bundle.start[("a_top", 1)]) < solver.Value(
        bundle.start[("b_low", 1)]
    )
    assert solver.Value(bundle.start[("b_low", 1)]) < solver.Value(
        bundle.start[("c_open", 1)]
    )


def test_polish_skips_when_incumbent_already_valid():
    snap = _three_sight_snap()
    enriched = enrich(snap)
    bundle = build_model(enriched)
    tiers = {t.name: t for t in build_objectives(bundle, enriched)}
    terms, _bound = build_violation_terms(bundle, snap)
    # 正序 incumbent：覆盖优先 + 逆序数最小（主梯已证 0 可达）。
    bundle.model.Minimize(100000 * tiers["coverage"].expression + sum(terms))
    incumbent = cp_model.CpSolver()
    incumbent.parameters.num_workers = 1
    incumbent.parameters.random_seed = 7
    incumbent.parameters.max_deterministic_time = 1.0
    incumbent.parameters.max_time_in_seconds = 30.0
    status = incumbent.Solve(bundle.model)
    assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    assert evaluate_linear(incumbent, sum(terms)) == 0
    assert (
        _polish_priority_order(
            bundle, enriched, tiers["preference"], incumbent, wall_s=10.0
        )
        is None
    )
