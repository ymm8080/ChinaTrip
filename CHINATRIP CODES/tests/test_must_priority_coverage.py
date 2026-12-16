"""2026-12-13 用户令：当日容量不足时严格按用户手排清单顺序保留 ——
「KEEP SITES IN SEQUENCE OF MANUAL DEFINED SITE (MUST GO, wish list), then
HIGH PRIORITY SITE AND REMOVE LOW PRIORITY SITE」。即必去清单(must_visits)
行序在前、想去清单(wish list)行序在后，先删最靠后的低优先点；
site_rank / quality / 点评数 **不再** 二次重排用户手排顺序。

it-ecb072686a07 实录：北京「北京环球度假区」在必去清单第 2 位，却被引擎删掉，
反而保留了排在其后的颐和园/故宫/天坛等；慕田峪长城(清单第 9 位)被抬到引擎第 2
位。修复后：清单靠前的必留，靠后的先删。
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


def _snap(musts, cands, *, days, cities, wishes=()):
    return FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=days,
            cities=tuple(cities),
            musts=tuple(musts),
            wishes=tuple(wishes),
        ),
        candidates=tuple(cands),
        source="synthetic",
    )


def _super_increasing(weights, rids_in_order):
    for i in range(len(rids_in_order)):
        lower = sum(weights[r] for r in rids_in_order[i + 1 :])
        assert weights[rids_in_order[i]] > lower, (rids_in_order[i], weights)


def test_weights_follow_manual_order_per_city():
    """同城严格按清单行序赋权，rank/quality 颠倒也不改变顺序；跨城各建一梯。"""
    musts = [
        _req("r1", "京甲"),
        _req("r2", "京乙"),
        _req("r3", "京丙"),
        _req("r4", "西安甲"),
        _req("r5", "西安乙"),
    ]
    # 故意让 rank/quality 与行序相反：行序第一的 r1 档最低、分最差。
    cands = [
        _cand("c1", "京甲", rid="r1", city="北京", site_rank=40, quality=1),
        _cand("c2", "京乙", rid="r2", city="北京", site_rank=10, quality=46),
        _cand("c3", "京丙", rid="r3", city="北京", site_rank=0, quality=80),
        _cand("c4", "西安甲", rid="r4", city="西安", site_rank=40, quality=1),
        _cand("c5", "西安乙", rid="r5", city="西安", site_rank=0, quality=80),
    ]
    w = must_coverage_weights(
        _snap(musts, cands, days=2, cities=["北京", "西安"]).request, cands
    )
    # 北京：行序 r1 > r2 > r3，且严格超递增
    _super_increasing(w, ["r1", "r2", "r3"])
    # 西安：行序 r4 > r5
    _super_increasing(w, ["r4", "r5"])
    # 跨城各建一梯：西安只有 2 位，最高位=2（不被北京 3 位梯抬高）
    assert w["r4"] == 2 and w["r5"] == 1


def test_list_order_beats_quality_and_rating():
    """同城行序优先：数据分/点评数再高也不能插到清单前面。"""
    musts = [_req("r1", "A"), _req("r2", "B"), _req("r3", "C")]
    cands = [
        _cand("c1", "A", rid="r1", site_rank=10, quality=1, rc=10),
        _cand("c2", "B", rid="r2", site_rank=10, quality=46, rc=9000),
        _cand("c3", "C", rid="r3", site_rank=10, quality=80, rc=100000),
    ]
    w = must_coverage_weights(
        _snap(musts, cands, days=1, cities=["北京"]).request, cands
    )
    # 行序 A > B > C；C 的高分高评不再置顶
    _super_increasing(w, ["r1", "r2", "r3"])


def test_it_ecb_second_must_survives_ahead_of_later_unesco():
    """北京清单第 2 位（低档环球度假区）必须压过第 3 位（UNESCO 颐和园）。"""
    musts = [
        _req("r1", "老北京胡同游"),
        _req("r2", "北京环球度假区"),
        _req("r3", "颐和园"),
    ]
    cands = [
        _cand("c1", "老北京胡同游", rid="r1", site_rank=10, quality=44),
        _cand("c2", "北京环球度假区", rid="r2", site_rank=40, quality=48),
        _cand("c3", "颐和园", rid="r3", site_rank=0, quality=77),
    ]
    w = must_coverage_weights(
        _snap(musts, cands, days=1, cities=["北京"]).request, cands
    )
    _super_increasing(w, ["r1", "r2", "r3"])
    assert w["r2"] > w["r3"]


def test_twin_city_scenario_dominates_lower_tail():
    """清单靠前的点压过其后所有低优先点之和（it-daa30ed6db57 的同序回归）。"""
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

    # 西安清单首位（兵马俑）压过其后全部
    assert w["r13"] > sum(w[f"r{k}"] for k in range(14, 25))
    # 北京第 2 位（慕田峪）压过排在它之后的全部点
    assert w["r2"] > sum(w[f"r{k}"] for k in range(3, 13))
    # 北京前排 4 点整体压过其后全部
    assert min(w[f"r{k}"] for k in (1, 2, 3, 4)) > max(
        w[f"r{k}"] for k in (5, 6, 7, 8, 9, 10, 11, 12)
    )


def test_head_of_list_survives_under_capacity():
    """1 天 5 张必去、每日观光 ≤4：删清单末位，而不是删档位最低的首位。"""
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
    # 清单首位保留；清单末位（哪怕档位最高）先让位
    assert "r1" not in unplaced and "cr1" in placed, sol.unplaced
    assert "r5" in unplaced, sol.unplaced


def test_musts_precede_wishes_in_city_ladder():
    """必去清单永远排在想去清单之前（必去全部之后才轮到心愿）。"""
    musts = [_req("m1", "必去点")]
    wishes = [RequestedItem(rid="w1", name="心愿点", kind="wish")]
    cands = [
        _cand("cm", "必去点", rid="m1", site_rank=40, quality=1),
        _cand("cw", "心愿点", rid="w1", site_rank=0, quality=80),
    ]
    w = must_coverage_weights(
        _snap(musts, cands, days=1, cities=["北京"], wishes=wishes).request, cands
    )
    _super_increasing(w, ["m1", "w1"])


def test_remote_does_not_change_priority_and_unbound_wish_stays_at_floor():
    """remote 不是优先级：仍按清单行序；绑定不到城市的心愿保持地板 1。"""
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
    # 想去 wish（八达岭）无候选 → 地板 1，且不能顶替用户 must
    assert w["hw1"] == 1
    # 行序 r1 > r2；故宫 quality=79 再高也不能插到慕田峪前面
    _super_increasing(w, ["r1", "r2"])
    assert w["r1"] > w["r2"]


def test_remote_must_uses_normal_priority_in_own_city_ladder():
    """远郊只影响独立日/早出发；覆盖权重仍按各城清单序建梯。"""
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
    assert w["r1"] == 4 and w["r2"] == 2
    # 北京：首位高于其下两点之和（1+1）；上海：2 高于 1。
    assert w["r1"] > w["r4"] + w["r5"]
    assert w["r2"] > w["r3"]


def test_list_order_ignores_serial_component_rank():
    """串号子项 rank20 不再抬档：清单在前的串号子项就该排在普通高分点之前。"""
    musts = [_req("serial", "串号子项"), _req("plain", "普通高分点")]
    cands = [
        _cand("cs", "串号子项", rid="serial", site_rank=20, quality=10),
        _cand("cp", "普通高分点", rid="plain", site_rank=40, quality=80),
    ]
    w = must_coverage_weights(
        _snap(musts, cands, days=1, cities=["北京"]).request, cands
    )
    # 行序 serial 在前 → 权重更高，quality 80 不翻盘
    assert w["serial"] > w["plain"]
