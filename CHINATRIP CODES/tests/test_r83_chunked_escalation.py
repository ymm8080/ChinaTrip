# -*- coding: utf-8 -*-
"""R83：>5 天长行程路线日窗分块重解的索引、合并与承接契约。"""

from datetime import time
from types import SimpleNamespace

from app.services.itinerary.models import VisitItem
from app.services.trip_solver import chunked
from app.services.trip_solver.types import (
    CandidateItem,
    FactSnapshot,
    FixedPin,
    RequestedItem,
    Solution,
    SolutionItem,
    TripRequest,
)


def _cand(idx, city="上海", *, kind="fill", rid=None):
    return CandidateItem(
        cid="c%d" % idx,
        poi_id="p%d" % idx,
        name="景点%d" % idx,
        city=city,
        kind=kind,
        rid=rid,
        category="sight",
        tier=3,
        lon=121.47,
        lat=31.23,
        opening_hours="09:00-18:00",
    )


def _snapshot(days=6, cities=("上海",), candidates=None, **request_kw):
    return FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=days,
            cities=cities,
            start_date="2026-12-07",
            **request_kw,
        ),
        candidates=tuple(
            candidates
            if candidates is not None
            else [_cand(i, cities[-1]) for i in range(12)]
        ),
        weather=(),
    )


def _visit(day):
    return VisitItem(
        item_id="v%d" % day,
        name="景点",
        city="上海",
        day=day,
        category="attraction",
        start_time=time(9, 0),
        end_time=time(10, 0),
    )


def _plan(counts):
    return SimpleNamespace(
        days=[
            SimpleNamespace(day=i + 1, items=[_visit(i + 1) for _ in range(count)])
            for i, count in enumerate(counts)
        ],
        assumptions=[],
    )


def _outcome(plan):
    return SimpleNamespace(plan=plan, requested="cpsat")


def test_route_blocks_single_city_split():
    blocks = chunked._route_blocks(_snapshot(days=8))
    assert [(b.city, b.start, b.end) for b in blocks] == [
        ("上海", 1, 4),
        ("上海", 5, 8),
    ]


def test_route_blocks_default_multicity_cover_in_order():
    snap = _snapshot(
        days=8,
        cities=("北京", "上海", "西安", "杭州"),
        candidates=[],
    )
    blocks = chunked._route_blocks(snap)
    assert [(b.city, b.start, b.end) for b in blocks] == [
        ("上海", 1, 2),
        ("西安", 3, 5),
        ("杭州", 6, 8),
    ]
    assert sum(b.days for b in blocks) == 8


def test_prepare_shifts_dates_hints_and_weather():
    requested = _cand(20, kind="requested", rid="r1")
    snap = _snapshot(
        days=6,
        candidates=[*_snapshot().candidates, requested],
        musts=(RequestedItem(rid="r1", name="景点20", day_hint=5),),
        arrival_time="10:00",
        departure_time="18:00",
    )
    snap = FactSnapshot(
        schema_version=snap.schema_version,
        request=snap.request,
        candidates=snap.candidates,
        weather=(
            ("p0", "2026-12-07", "rain"),
            ("p20", "2026-12-11", "rain"),
        ),
    )
    prepared, forced = chunked._prepare_blocks(snap, chunked._route_blocks(snap))
    assert forced == []
    assert len(prepared) == 2
    first, second = prepared
    assert first[1].request.start_date == "2026-12-07"
    assert first[1].request.arrival_time == "10:00"
    assert first[1].request.departure_time is None
    assert second[1].request.start_date == "2026-12-11"
    assert second[1].request.musts[0].day_hint == 1
    assert second[1].request.arrival_time is None
    assert second[1].request.departure_day == 2
    assert [w[1] for w in first[1].weather] == ["2026-12-07"]
    assert [w[1] for w in second[1].weather] == ["2026-12-11"]


def test_prepare_rejects_never_relax_pins():
    snap = _snapshot(
        days=6,
        pins=(FixedPin(rid="r1", day=2, start_min=540, cid="c0"),),
    )
    assert chunked._prepare_blocks(snap, chunked._route_blocks(snap)) is None


def test_merge_shifts_items_unplaced_and_all_anchors():
    blocks = [chunked._Block("上海", 1, 4), chunked._Block("上海", 5, 8)]

    def solution(cid):
        return Solution(
            status="FEASIBLE",
            items=[SolutionItem(cid=cid, day=1, start_min=540, end_min=630)],
            unplaced=[{"rid": "u", "day": 1}],
            access_legs=[{"cid": cid, "day": 1}],
            meal_anchors=[{"day": 1, "slot": "lunch"}],
            hotel_anchors=[{"day": 1, "slot": "morning"}],
            disclosures=["same"],
        )

    merged = chunked._merge_solutions(
        [
            (blocks[0], None, solution("a")),
            (blocks[1], None, solution("b")),
        ]
    )
    assert [i.day for i in merged.items] == [1, 5]
    assert merged.unplaced[1]["day"] == 5
    assert merged.access_legs[1]["day"] == 5
    assert merged.meal_anchors[1]["day"] == 5
    assert merged.hotel_anchors[1]["day"] == 5
    assert merged.disclosures == ["same"]


def test_chunked_escalation_serves_strictly_better_plan(monkeypatch):
    snap = _snapshot(days=6)

    def fake_solve(rows, _budget):
        solved = []
        for block, sub in rows:
            solved.append(
                (
                    block,
                    sub,
                    Solution(
                        status="FEASIBLE",
                        items=[
                            SolutionItem(
                                cid=sub.candidates[0].cid,
                                day=1,
                                start_min=540,
                                end_min=630,
                            )
                        ],
                    ),
                )
            )
        return solved

    captured = {}

    def fake_assemble(solution, snapshot, lang="zh"):
        captured["solution"] = solution
        return _plan([1] * 6)

    monkeypatch.setattr(chunked, "_solve_prepared", fake_solve)
    monkeypatch.setattr("app.services.trip_solver.assembly.assemble", fake_assemble)
    out = chunked.try_chunked_escalation(snap, _outcome(_plan([0, 1, 0, 0, 0, 0])), 3.0)
    assert out is not None and out.engine == "cpsat"
    assert [i.day for i in captured["solution"].items] == [1, 5]
    assert any("分 2 段重解" in a for a in out.plan.assumptions)


def test_chunked_escalation_discloses_origin_must_without_window(monkeypatch):
    # An origin-city must with no activity window is unplaceable in the
    # full model too: the chunked plan must disclose it, never drop it.
    requested = _cand(20, city="上海", kind="requested", rid="r1")
    snap = _snapshot(
        days=6,
        cities=("上海", "杭州"),
        candidates=[*_snapshot(days=6, cities=("杭州",)).candidates, requested],
        musts=(RequestedItem(rid="r1", name="景点20"),),
    )

    def fake_solve(rows, _budget):
        return [
            (
                block,
                sub,
                Solution(
                    status="FEASIBLE",
                    items=[
                        SolutionItem(
                            cid=sub.candidates[0].cid,
                            day=1,
                            start_min=540,
                            end_min=630,
                        )
                    ],
                ),
            )
            for block, sub in rows
        ]

    monkeypatch.setattr(chunked, "_solve_prepared", fake_solve)
    monkeypatch.setattr(
        "app.services.trip_solver.assembly.assemble",
        lambda solution, snapshot, lang="zh": _plan([1] * 6),
    )
    out = chunked.try_chunked_escalation(snap, _outcome(_plan([0, 1, 0, 0, 0, 0])), 3.0)
    assert out is not None
    assert {"rid": "r1", "name": "景点20"} in out.solution.unplaced
    assert all(item.cid != "c20" for item in out.solution.items)


def test_strictly_better_never_trades_one_axis_for_worse_other():
    assert chunked._strictly_better((0, 0), (1, 0))
    assert chunked._strictly_better((1, 0), (1, 1))
    assert not chunked._strictly_better((0, 1), (1, 0))
    assert not chunked._strictly_better((1, 0), (1, 0))


def test_prepare_distributes_same_city_requests():
    first = _cand(20, kind="requested", rid="r1")
    second = _cand(21, kind="requested", rid="r2")
    snap = _snapshot(
        days=8,
        candidates=[*_snapshot(days=8).candidates, first, second],
        musts=(
            RequestedItem(rid="r1", name="景点20"),
            RequestedItem(rid="r2", name="景点21"),
        ),
    )
    prepared, forced = chunked._prepare_blocks(snap, chunked._route_blocks(snap))
    assert forced == []
    assert [block.start for block, _sub in prepared] == [1, 5]
    assert [len(sub.request.musts) for _block, sub in prepared] == [1, 1]


def test_route_blocks_closed_route_tail_marker_skipped():
    blocks = chunked._route_blocks(
        _snapshot(days=7, cities=("上海", "杭州", "上海"), candidates=[])
    )
    assert [(b.city, b.start, b.end) for b in blocks] == [
        ("杭州", 1, 4),
        ("杭州", 5, 7),
    ]


def test_route_blocks_match_city_suffix_names():
    blocks = chunked._route_blocks(
        _snapshot(days=8, cities=("北京", "西安市", "杭州"), candidates=[])
    )
    assert [(b.city, b.start, b.end) for b in blocks] == [
        ("西安市", 1, 4),
        ("杭州", 5, 8),
    ]


def test_route_blocks_refuse_closed_route_with_origin_stay():
    snap = _snapshot(
        days=7, cities=("上海", "杭州", "上海"), candidates=[], origin_days=1
    )
    assert chunked._route_blocks(snap) is None


def test_solve_prepared_abandons_wall_capped_block_without_placement(monkeypatch):
    """墙帽截断 + 整块没落点 = 残缺块：不承接，回落原盘。

    R83 的失灵形态：机器忙时墙帽先于 dtime 触发，块 1 的 FEASIBLE 只剩食宿
    行、景点一个没排上；合并后仍「严格更优」于全空原盘，于是被当成增益服务，
    用户拿到「分 2 段重解」却有四天没内容。增益路径只接完整块。
    """
    cands = [_cand(i, "西安市") for i in range(6)] + [
        _cand(100 + i, "杭州") for i in range(6)
    ]
    snap = _snapshot(days=8, cities=("北京", "西安市", "杭州"), candidates=cands)
    prepared, _forced = chunked._prepare_blocks(snap, chunked._route_blocks(snap))
    assert [b.city for b, _sub in prepared] == ["西安市", "杭州"]

    from app.services.trip_solver.model import solve as solve_mod

    def capped(items):
        def fake(enriched, budget_s=0.0, tier_det=None, tier2_det=None):
            return SimpleNamespace(
                status="FEASIBLE",
                items=tuple(items),
                wall_capped=True,
                wall_ms=45000,
            )

        return fake

    only_lodging = [SimpleNamespace(cid="h1", category="hotel", day=1)]
    monkeypatch.setattr(solve_mod, "solve_snapshot", capped(only_lodging))
    assert chunked._solve_prepared(prepared, 3.0) is None

    # 同样被墙帽截断、但确实排上了景点：仍算有效块，照常承接。
    placed = [SimpleNamespace(cid="x1", category="sight", day=1)]
    monkeypatch.setattr(solve_mod, "solve_snapshot", capped(placed))
    assert len(chunked._solve_prepared(prepared, 3.0) or ()) == 2


def test_block_budget_keeps_total_within_two_single_raises():
    """不变量：整次分块重解的预算 ≤ 两次单次升级（2×CHUNK_BUDGET_S）。

    原断言写死 45.0 / 30.0——那是 12-05 前 CHUNK_BUDGET_S=45 的算术结果，
    预算一调（45→20s 收敛延迟）整条门就红，守的不变量却没人看。改成对着
    常量算，调数字不再误伤；三块/八块的分配与下限仍然钉住。
    """
    ceiling = chunked.CHUNK_BUDGET_S
    assert chunked._block_budget(2, 3.0) == ceiling  # 2 块：每块吃满天花板
    assert chunked._block_budget(3, 3.0) == 2.0 * ceiling / 3.0  # 3 块：总量仍 ≤ 2×
    assert chunked._block_budget(8, 3.0) == chunked.CHUNK_MIN_BUDGET_S  # 块多：落到下限


def test_chunked_escalation_real_path_fills_empty_days(monkeypatch):
    # Real enrich/solve/assemble on a small synthetic pool: the merged plan
    # stays well-formed. Tiers are lowered only to keep the suite fast.
    # 2026-12-04 去抖（二修）：抖源是墙帽，不是 dtime 太小。
    # 上一版把两个旋钮同比放大 4×（0.5/5s → 2.0/20s），墙钟与搜索量的
    # 比值没动，于是照样贴在刀锋上（探针实测两块 max_time=20s 全被打满、
    # Solution.wall_capped=True、单块 20.1s、整测 47s）；搜索走到第几步
    # 由机器速度决定 → 高负载下块 1 停在可行点之前 → [0,0,0,0,4,4] 红。
    # 正解是把两个旋钮拆开：dtime 决定搜多少（num_workers=1 + 固定 seed，
    # 机器无关），墙帽退成纯安全网、不再参与决定结果。
    # 探针实证 det=0.5 / wall=90s：两块 7.8s、wall_capped=False、
    # [4,4,4,4,4,4]；整测 18.5s，比旧口径还快一半。
    monkeypatch.setattr(chunked, "CHUNK_TIER_DET", 0.5)
    monkeypatch.setattr(chunked, "CHUNK_TIER2_DET", 0.5)
    monkeypatch.setattr(chunked, "CHUNK_BUDGET_S", 90.0)
    monkeypatch.setattr(chunked, "CHUNK_MIN_BUDGET_S", 90.0)
    # must be a well-formed engine plan and strictly fuller than the old one.
    # 30 sights: the first chunk must not starve the second one.
    snap = _snapshot(days=6, candidates=[_cand(i) for i in range(30)])
    old = _outcome(_plan([0, 0, 0, 0, 0, 0]))
    out = chunked.try_chunked_escalation(snap, old, 3.0)
    assert out is not None and out.engine == "cpsat"
    # 墙帽一响，这条用例测的就不是引擎，而是机器负载（chunked 已经把
    # 任一块的 wall_capped 透传到合并解）。先在这里挂，下一次红的时候
    # 直接读出「预算被打满」，不必从空块倒推求解器为什么没搜到点。
    assert not out.solution.wall_capped, (
        "墙帽截断：本次运行被机器负载污染，结果不可复现"
    )
    assert [d.day for d in out.plan.days] == [1, 2, 3, 4, 5, 6]
    sights = [
        sum(
            1
            for item in day.items
            if (getattr(item, "category", "") or "")
            not in ("food", "hotel", "transport", "transfer")
        )
        for day in out.plan.days
    ]
    assert all(count >= 1 for count in sights), sights
    assert [item.day for item in out.solution.items] == sorted(
        item.day for item in out.solution.items
    )
    assert all(1 <= item.day <= 6 for item in out.solution.items)
    assert any("分 2 段重解" in text for text in out.plan.assumptions)
