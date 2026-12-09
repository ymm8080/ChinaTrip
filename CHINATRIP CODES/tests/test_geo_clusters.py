"""候选站点地理聚类（CP-SAT 第一现场）回归。

2026-12-05 用户令：「candidate sites cluster on geographic at the first
place, not last step」。本文件锁：

1. `assign_geo_clusters` 在快照装配期按用户输入点做 2km 紧凑分簇，
   同址点同簇、远点异簇；普通餐卡和自动补点不参与；
2. CP-SAT 的 `_near_colocate_pairs` 使用第一现场的 `geo_cluster`：同簇
   requested 对放宽到簇半径（>5km 也算同片），但 fill×fill 不奖励
   （否则整簇 fill 被挤到一天、破坏日平衡）。
"""

from __future__ import annotations

from app.services.trip_solver.inputs.geo_clusters import assign_geo_clusters
from app.services.trip_solver.model.objectives import _near_colocate_pairs
from app.services.trip_solver.types import CandidateItem, FactSnapshot, TripRequest


def _cand(
    cid,
    name,
    lon,
    lat,
    *,
    city="西安",
    rid=None,
    geo_cluster=None,
    category="attraction",
):
    return CandidateItem(
        cid=cid,
        name=name,
        kind="requested" if rid else "fill",
        rid=rid,
        category=category,
        city=city,
        lon=lon,
        lat=lat,
        opening_hours="09:00-18:00",
        suggested_duration_min=90,
        geo_cluster=geo_cluster,
    )


# ---------------------------------------------------------------------------
# 1) 第一现场聚类
# ---------------------------------------------------------------------------


def test_assign_geo_clusters_keeps_same_venue_pair_together():
    # 西安 3 日窗：曼蒂广场同址两点（≈0.1km）+ 临潼远点。
    cands = [
        _cand("c1", "长安十二时辰主题街区", 108.966004, 34.21198, rid="r1"),
        _cand("f1", "长安十二时辰·唐宴", 108.966054, 34.212854, rid="r2"),
        _cand("x1", "秦始皇帝陵博物院", 109.28197, 34.38624, rid="r3"),
    ]
    got = assign_geo_clusters(cands, {"西安": 3})
    assert got["c1"] == got["f1"], "同址点必须在第一现场同簇"
    assert got["x1"] != got["c1"], "远郊点不并入市中心簇"


def test_assign_geo_clusters_skips_candidates_without_coordinates():
    cands = [_cand("a", "无坐标点", None, None)]
    assert assign_geo_clusters(cands, {"西安": 2}) == {}


def test_assign_geo_clusters_never_merges_compact_groups_to_fit_city_days():
    """旅游天数不是簇数上限：8 个用户点始终保持 2km 的 8 小簇。

    一天可以组合多个小簇，不能为凑三天改用 5/7km 造巨型簇。
    """
    cands = [
        _cand(f"p{i}", f"点{i}", 121.40 + i * 0.03, 31.23, city="上海", rid=f"r{i}")
        for i in range(8)
    ]

    def count(city_days):
        got = assign_geo_clusters(cands, {"上海": city_days})
        return len(set(got.values()))

    assert count(8) == 8
    assert count(4) == 8
    assert count(3) == 8


def test_assign_geo_clusters_excludes_fills_and_normal_meal_cards():
    sight = _cand("s", "用户景点", 108.90, 34.20, rid="rs")
    fill = _cand("f", "自动补点", 108.9001, 34.2001)
    meal = _cand("m", "普通餐厅候选", 108.9002, 34.2002, category="food")
    got = assign_geo_clusters([sight, fill, meal], {"西安": 1})
    assert set(got) == {"s"}


def test_assign_geo_clusters_keeps_user_specified_restaurant():
    sight = _cand("s", "用户景点", 108.90, 34.20, rid="rs")
    food = _cand("food", "指定餐厅", 108.9001, 34.2001, rid="rf", category="food")
    got = assign_geo_clusters([sight, food], {"西安": 1})
    assert got["food"] == got["s"]


# ---------------------------------------------------------------------------
# 2) CP-SAT 使用第一现场簇
# ---------------------------------------------------------------------------


def _snapshot(*cands):
    return FactSnapshot(
        schema_version=2,
        request=TripRequest(days=3, cities=("西安",)),
        candidates=tuple(cands),
    )


def test_near_colocate_pairs_use_first_place_cluster_radius():
    # requested + fill 同簇、相距 ~8km（>5km NEAR_SAMEDAY）：仍进同日奖励对。
    a = _cand("a", "街区", 108.90, 34.20, rid="r-a", geo_cluster="西安#0")
    b = _cand("b", "同片区点", 108.99, 34.20, geo_cluster="西安#0")
    pairs = _near_colocate_pairs(_snapshot(a, b))
    assert [(p[0].cid, p[1].cid) for p in pairs] == [("a", "b")]


def test_near_colocate_pairs_do_not_reward_fill_only_cluster():
    # fill×fill 即使同簇也不奖励——避免整簇填充被挤到一天。
    a = _cand("a", "填充甲", 108.966, 34.212, geo_cluster="西安#0")
    b = _cand("b", "填充乙", 108.9661, 34.2121, geo_cluster="西安#0")
    assert _near_colocate_pairs(_snapshot(a, b)) == []


def test_near_colocate_pairs_respect_5km_without_shared_cluster():
    a = _cand("a", "甲", 108.90, 34.20, rid="r-a")
    b = _cand("b", "乙", 108.99, 34.20)  # ~8km，无同簇
    assert _near_colocate_pairs(_snapshot(a, b)) == []
