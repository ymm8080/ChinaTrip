"""2026-12-05 用户令：容量不够时「keep most prioritized sites」，删点序在
CP-SAT 覆盖层内按 **user inputs → site tier(名录秩) → rate(数据分) →
rate number(点评数) → 片单行序** 排（城内严格超递增）。

it-daa30ed6db57 实录：慕田峪长城（UNESCO 本体）被南锣+798 两张低档点合力
挤掉；兵马俑被串号子项/抵达日时辰挤掉。修复后：低档点先被删，头档必去按
超递增权重永远保留。
"""

from __future__ import annotations

from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.model.objectives import must_coverage_weights
from app.services.trip_solver.model.solve import solve_snapshot
from app.services.trip_solver.types import (
    CandidateItem,
    FactSnapshot,
    RequestedItem,
    TripRequest,
)


def _req(rid, name):
    return RequestedItem(rid=rid, name=name)


def _cand(
    cid,
    name,
    *,
    rid=None,
    city="北京",
    site_rank=40,
    quality=0.0,
    rc=0,
    dur=60,
    remote=False,
):
    return CandidateItem(
        cid=cid,
        name=name,
        kind="requested" if rid else "fill",
        rid=rid,
        city=city,
        category="attraction",
        tier=1,
        site_rank=site_rank,
        quality=quality,
        rating_count=rc,
        opening_hours="08:00-22:00",
        suggested_duration_min=dur,
        remote=remote,
    )


def _snap(musts, cands, *, days, cities):
    return FactSnapshot(
        schema_version=2,
        request=TripRequest(days=days, cities=tuple(cities), musts=tuple(musts)),
        candidates=tuple(cands),
        source="synthetic",
    )


def _super_increasing(weights, rids_in_order):
    for i in range(len(rids_in_order)):
        lower = sum(weights[r] for r in rids_in_order[i + 1 :])
        assert weights[rids_in_order[i]] > lower, (rids_in_order[i], weights)


def test_weights_super_increasing_per_city():
    """同城内严格超递增；跨城各建一梯（互不相压）。"""
    musts = [
        _req("r1", "京甲"),
        _req("r2", "京乙"),
        _req("r3", "京丙"),
        _req("r4", "西安甲"),
        _req("r5", "西安乙"),
    ]
    cands = [
        _cand("c1", "京甲", rid="r1", city="北京", site_rank=0, quality=79),
        _cand("c2", "京乙", rid="r2", city="北京", site_rank=10, quality=46),
        _cand("c3", "京丙", rid="r3", city="北京", site_rank=40, quality=1),
        _cand("c4", "西安甲", rid="r4", city="西安", site_rank=0, quality=77),
        _cand("c5", "西安乙", rid="r5", city="西安", site_rank=30, quality=61),
    ]
    w = must_coverage_weights(
        _snap(musts, cands, days=2, cities=["北京", "西安"]).request, cands
    )
    # 北京：名录秩 0 < 10 < 40 → r1 > r2 > r3，且超递增
    _super_increasing(w, ["r1", "r2", "r3"])
    # 西安：秩 0 < 30 → r4 > r5
    _super_increasing(w, ["r4", "r5"])
    # 跨城各建一梯：西安只有 2 位，最高位=2（不被北京 3 位梯抬高）
    assert w["r4"] == 2 and w["r5"] == 1


def test_tier_then_quality_order():
    """同城同档看数据分，数据分同看点评数。"""
    musts = [_req("r1", "A"), _req("r2", "B"), _req("r3", "C")]
    cands = [
        _cand("c1", "A", rid="r1", site_rank=10, quality=46, rc=100),
        _cand("c2", "B", rid="r2", site_rank=10, quality=46, rc=9000),
        _cand("c3", "C", rid="r3", site_rank=10, quality=48, rc=10),
    ]
    w = must_coverage_weights(
        _snap(musts, cands, days=1, cities=["北京"]).request, cands
    )
    # C(quality48) 最高；A/B 同分 → 点评数多者 B 高
    _super_increasing(w, ["r3", "r2", "r1"])


def test_twin_city_scenario_dominates_lower_tail():
    """慕田峪(UNESCO)/兵马俑(UNESCO) 压过其下所有低档点之和（it-daa30ed6db57）。"""
    bj = [
        ("故宫博物院", 0, 79, 0),
        ("慕田峪长城", 0, 78, 0),
        ("天坛", 0, 77, 0),
        ("颐和园", 0, 77, 0),
        ("天安门广场", 40, 1, 0),
        ("钟鼓楼", 10, 48, 0),
        ("南锣鼓巷", 10, 46, 0),
        ("798艺术区", 10, 45, 0),
        ("潘家园旧货市场", 40, 1, 0),
        ("西城区恭王府景区", 30, 78, 38000),
        ("海淀区圆明园景区", 30, 76, 28000),
        ("北京环球度假区", 40, 48, 0),
    ]
    xa = [
        ("秦始皇帝陵博物院", 0, 77, 66816),
        ("大雁塔大唐芙蓉园景区", 10, 75, 2351),
        ("西安钟楼", 10, 1, 0),
        ("华清宫", 10, 77, 0),
        ("长安十二时辰主题街区", 10, 1, 0),
        ("小雁塔", 10, 78, 0),
        ("兴教寺塔", 20, 78, 0),
        ("城墙·碑林历史文化景区", 30, 61, 0),
        ("永兴坊", 40, 1, 0),
        ("大唐不夜城步行街", 40, 45, 0),
        ("临潼骊山风景名胜区", 40, 1, 0),
        ("大明宫旅游景区", 40, 38, 0),
    ]
    musts, cands = [], []
    i = 0
    for name, sr, q, rc in bj:
        i += 1
        musts.append(_req(f"r{i}", name))
        cands.append(
            _cand(
                f"c{i}", name, rid=f"r{i}", city="北京", site_rank=sr, quality=q, rc=rc
            )
        )
    for name, sr, q, rc in xa:
        i += 1
        musts.append(_req(f"r{i}", name))
        cands.append(
            _cand(
                f"c{i}", name, rid=f"r{i}", city="西安", site_rank=sr, quality=q, rc=rc
            )
        )
    w = must_coverage_weights(
        _snap(musts, cands, days=6, cities=["北京", "西安"]).request, cands
    )

    # 兵马俑是西安唯一 rank0 → 压过其余全部
    assert w["r13"] > sum(w[f"r{k}"] for k in range(14, 25))
    # 慕田峪（北京 rank0 第 2）压过排在它之后的全部点
    assert w["r2"] > sum(w[f"r{k}"] for k in range(3, 13))
    # 同一 rank0 组（故宫/慕田峪/天坛/颐和园）整体压过 rank≥10 组
    assert min(w[f"r{k}"] for k in (1, 2, 3, 4)) > max(
        w[f"r{k}"] for k in (5, 6, 7, 8, 9, 10, 11, 12)
    )


def test_high_tier_last_in_list_beats_low_tier_first_under_capacity():
    """1 天 5 张必去、每日观光 ≤4：按 tier 删最低档，而不是按片单行序。

    首位（行序第一）若是低档点，必被删；末位若是 UNESCO 本体，必保留。
    """
    rows = [
        ("r1", "低档首位", 40, 0),
        ("r2", "次低", 40, 1),
        ("r3", "中档", 10, 46),
        ("r4", "高档", 10, 60),
        ("r5", "头档末位", 0, 77),
    ]
    musts, cands = [], []
    for rid, name, sr, q in rows:
        musts.append(_req(rid, name))
        cands.append(_cand(f"c{rid}", name, rid=rid, site_rank=sr, quality=q))
    sol = solve_snapshot(enrich(_snap(musts, cands, days=1, cities=["北京"])))
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
    unplaced = {u["rid"] for u in sol.unplaced}
    placed = {it.cid for it in sol.items}
    # 头档末位保留；低档首位让位
    assert "r5" not in unplaced and "cr5" in placed, sol.unplaced
    assert "r1" in unplaced, sol.unplaced


def test_remote_does_not_change_priority_and_wish_stays_at_floor():
    """remote 不是优先级：同名录档仍按 quality 排序，wish 保持地板 1。"""
    musts = [_req("r1", "慕田峪长城"), _req("r2", "故宫博物院")]
    cands = [
        CandidateItem(
            cid="c1",
            name="慕田峪长城",
            kind="requested",
            rid="r1",
            city="北京",
            category="attraction",
            tier=1,
            site_rank=0,
            quality=78.0,
            opening_hours="08:00-18:00",
            suggested_duration_min=240,
            remote=True,
        ),
        CandidateItem(
            cid="c2",
            name="故宫博物院",
            kind="requested",
            rid="r2",
            city="北京",
            category="attraction",
            tier=1,
            site_rank=0,
            quality=79.0,
            opening_hours="08:00-18:00",
            suggested_duration_min=240,
        ),
    ]
    request = TripRequest(
        days=1,
        cities=("北京",),
        musts=tuple(musts),
        wishes=(RequestedItem(rid="hw1", name="八达岭长城", kind="wish"),),
    )
    w = must_coverage_weights(request, cands)
    # 想去 wish（八达岭）未进梯 → 地板 1，且不能顶替用户 must
    assert w["hw1"] == 1
    # 两点同为 rank0：故宫 quality=79 高于远郊慕田峪的 78，remote 不得置顶。
    _super_increasing(w, ["r2", "r1"])
    assert w["r2"] > w["r1"]


def test_remote_must_uses_normal_priority_in_own_city_ladder():
    """远郊只影响独立日/早出发；覆盖权重仍按各城自己的优先级梯计算。"""
    musts = [
        _req("r1", "慕田峪长城"),
        _req("r4", "北京尾"),
        _req("r5", "北京更尾"),
        _req("r2", "上海科技馆"),
        _req("r3", "上海尾"),
    ]
    cands = [
        _cand(
            "c1",
            "慕田峪长城",
            rid="r1",
            city="北京",
            site_rank=0,
            quality=78.0,
            dur=240,
            remote=True,
        ),
        _cand("c4", "北京尾", rid="r4", city="北京", site_rank=40, quality=1.0),
        _cand("c5", "北京更尾", rid="r5", city="北京", site_rank=40, quality=2.0),
        _cand("c2", "上海科技馆", rid="r2", city="上海", site_rank=0, quality=77.0),
        _cand("c3", "上海尾", rid="r3", city="上海", site_rank=40, quality=3.0),
    ]
    w = must_coverage_weights(
        _snap(musts, cands, days=4, cities=["北京", "上海"]).request, cands
    )
    # 北京本城 3 位 → 最高位 = 2^2 = 4；上海本城 2 位 → 最高位 = 2^1 = 2。
    # 旧全局抬权会让 r1 超过全部（同级膨胀），本城口径必须收回各自的梯子。
    assert w["r1"] == 4 and w["r2"] == 2
    # 北京：rank0 自然居首（4），严格高于其下两点之和（1+1）；上海：2 高于 1。
    assert w["r1"] > w["r4"] + w["r5"]
    assert w["r2"] > w["r3"]


def test_serial_component_rank_20_is_normal_tier():
    """串号子项 rank20 与普通 rank40 同档，由 quality 决定保留顺序。"""
    musts = [_req("serial", "串号子项"), _req("plain", "普通高分点")]
    cands = [
        _cand("cs", "串号子项", rid="serial", site_rank=20, quality=10),
        _cand("cp", "普通高分点", rid="plain", site_rank=40, quality=80),
    ]
    w = must_coverage_weights(
        _snap(musts, cands, days=1, cities=["北京"]).request, cands
    )
    assert w["plain"] > w["serial"]
