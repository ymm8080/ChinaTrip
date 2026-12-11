"""geo 聚类 + 计划级查全率（§6.1 / §8.2.6）测试。"""

from app.services.itinerary.geo import area_labels, cluster_days


def _c(name, lon, lat, ba=None):
    return {
        "name": name,
        "business_area": ba,
        "location": {"lon": lon, "lat": lat},
    }


def test_cluster_days_groups_by_geography():
    cands = [
        _c("东1", 121.50, 31.24, "外滩"),
        _c("东2", 121.51, 31.24, "外滩"),
        _c("西1", 121.20, 31.20, "虹桥"),
        _c("西2", 121.19, 31.21, "虹桥"),
        _c("无坐标", None, None),
    ]
    clusters = cluster_days(cands, 2)
    assert clusters[0] == clusters[1]  # 同在东侧
    assert clusters[2] == clusters[3]  # 同在西侧
    assert clusters[0] != clusters[2]  # 东西分离
    assert clusters[4] is None  # 无坐标不参与

    labels = area_labels(cands, clusters)
    east = labels[clusters[0]]
    west = labels[clusters[2]]
    assert {east, west} == {"外滩", "虹桥"}


def test_cluster_days_degenerate_inputs():
    assert cluster_days([], 3) == []
    assert cluster_days([{"location": None}], 2) == [None]
    assert cluster_days([_c("a", 1, 1)], 0) == [None]


def test_cluster_days_distance_cap_10km():
    # 片区归属距离上限（2026-11-07 用户拍板「geo_cluster 距离上限 10 公
    # 里」）：k 耗尽后 55km 离群点不再被拖进最近簇（旧版大足石刻挂进成
    # 都市区簇=「同片区同天」假象）→ None 走无归属路径；近点不受影响。
    cands = [
        _c("城1", 104.06, 30.66),
        _c("城2", 104.07, 30.66),  # ~1km，正常归属
        _c("远点", 104.55, 30.66),  # ~47km，k=1 时无处安放
    ]
    assert cluster_days(cands, 1) == [0, 0, None]
    # k=2 时远点自成一簇（种子），归属正常
    assert cluster_days(cands, 2) == [0, 0, 1]


def test_cluster_days_cap_boundary_just_under():
    # 边界：~9km 点仍归属（上限内），~11km 不归属
    cands = [
        _c("锚", 104.06, 30.66),
        _c("近", 104.06, 30.74),  # ~8.9km
        _c("远", 104.06, 30.76),  # ~11.1km
    ]
    assert cluster_days(cands, 1) == [0, 0, None]


def test_cluster_days_merges_same_area_forced_k_split():
    # 2026-12 用户实录（上海 2 日案）：上海中心大厦 / 东方明珠广播电视塔
    # 同属陆家嘴、约 3km——k=2（当日窗口天数）不应把同片区簇硬拆成两簇，
    # 否则分到两天（「一天不去同一片」）。强制补足 k 簇后的同片区合并。
    cands = [
        _c("上海中心大厦", 121.508, 31.234, "陆家嘴"),
        _c("东方明珠广播电视塔", 121.533, 31.222, "陆家嘴"),
    ]
    assert cluster_days(cands, 1) == [0, 0]
    assert cluster_days(cands, 2) == [0, 0]
    assert cluster_days(cands, 3) == [0, 0]
    assert area_labels(cands, cluster_days(cands, 2))[0] == "陆家嘴"


def test_cluster_days_merges_tight_group_split_by_seed_count():
    # 6 个紧凑相连点（~0.5km 间隔）+ k=2：强制 2 簇后同片区合并回一簇。
    cands = [_c(f"陆家嘴景{i}", 121.50 + 0.005 * i, 31.23, "陆家嘴") for i in range(6)]
    assert cluster_days(cands, 2) == [0] * 6
    assert cluster_days(cands, 3) == [0] * 6


def test_cluster_days_co_located_pair_beyond_seed_cap_stays_together():
    # 2026-12-05 长安十二时辰案：k 个种子都落在远端锚附近，一对同址点
    # （≈0.1km）双双超 10km 归属上限——旧实现双双 None、各自走无归属
    # 路径被拆到不同天。同址/相连的 None 点必须自成一簇（同日）。
    cands = [
        _c("远端锚", 104.06, 30.66),  # 种子在这里
        _c("长安十二时辰主题街区", 104.55, 30.72),  # ~48km，超种子覆盖
        _c("长安十二时辰·唐宴", 104.5501, 30.7201),  # 与街区 ≈0.13km
    ]
    clusters = cluster_days(cands, 1)
    assert clusters[0] == 0
    assert clusters[1] is not None
    assert clusters[1] == clusters[2], "同址点不得各自 None 漂到不同天"


def test_cluster_days_no_transitive_single_linkage_collapse():
    # 2026-12-07：旧事后合并在 A-B≤10km、B-C≤10km 时链式把整条线并成
    # 一簇（k 形同虚设，「一簇一天」无从落地）。种子互距 >10km 后，18km
    # 跨度的三点必须分成两簇，城心点不再被近邻拖走。
    cands = [
        _c("A", 108.900, 34.0),
        _c("B", 108.998, 34.0),  # A+~9km
        _c("C", 109.096, 34.0),  # B+~9km，A+~18km
    ]
    clusters = cluster_days(cands, 3)
    assert clusters[0] == clusters[1]
    assert clusters[2] != clusters[0]


def test_cluster_days_unassigned_group_not_reabsorbed_by_near_member():
    # 超 10km 上限的 None 成组簇不得经「某个已归属成员离它 <10km」被
    # 重新拖回原簇——那等于绕过归属上限，把远点塞回城心日。
    cands = [
        _c("锚", 108.900, 34.0),
        _c("近", 108.998, 34.0),  # ~9km，归属锚
        _c("远1", 109.090, 34.0),  # ~17.5km from 锚 / ~8.5km from 近
        _c("远2", 109.091, 34.0),  # 与远1 同址
    ]
    clusters = cluster_days(cands, 1)
    assert clusters[0] == clusters[1] == 0
    assert clusters[2] is not None
    assert clusters[2] == clusters[3]
    assert clusters[2] != clusters[0]


def test_cluster_days_lone_far_point_still_unassigned():
    # 距离上限语义不变：孤零零的超限点（10km 内没有同类 None 点）仍 None。
    cands = [
        _c("锚", 104.06, 30.66),
        _c("近", 104.06, 30.74),  # ~8.9km，正常归属
        _c("独立远点", 104.55, 30.66),  # ~47km，附近无相邻点
    ]
    assert cluster_days(cands, 1) == [0, 0, None]


def test_area_labels_fallback_to_index():
    cands = [_c("a", 121.5, 31.2), _c("b", 121.5, 31.21)]
    clusters = cluster_days(cands, 1)
    assert area_labels(cands, clusters)[0].startswith("片区")


# --- 覆盖率 + 天气建议（§8.2.6 / §8.1.4） -----------------------------------


def test_premium_coverage_gaps_flags_unpicked_5a():
    from app.services.itinerary.coverage import premium_coverage_gaps

    candidates = [
        {"name": "故宫", "tags": ["5a"]},
        {"name": "外滩", "tags": []},
        {"name": "莫高窟", "tags": ["unesco", "5a"]},
    ]
    gaps = premium_coverage_gaps(["外滩"], candidates)
    assert {g["name"] for g in gaps} == {"故宫", "莫高窟"}


def test_rain_swap_advice_only_when_rain_and_outdoor():
    from app.services.itinerary.coverage import rain_swap_advice

    day = [{"name": "广场", "rain_ok": "no"}, {"name": "博物馆", "rain_ok": "yes"}]
    assert rain_swap_advice("小雨", day) is not None
    assert "对调" in rain_swap_advice("小雨", day)
    assert rain_swap_advice("晴", day) is None  # 无雨不提
    assert rain_swap_advice("小雨", [{"name": "馆", "rain_ok": "yes"}]) is None


def test_premium_coverage_gaps_shows_all_by_default():
    # 2026-10-31 用户拍板：白名单只显示前 3 条被质疑——默认全量，
    # max_missing 仅供测试收窄
    from app.services.itinerary.coverage import premium_coverage_gaps

    candidates = [{"name": f"5a景区{i}", "tags": ["5a"]} for i in range(1, 6)]
    gaps = premium_coverage_gaps(["外滩"], candidates)
    assert [g["name"] for g in gaps] == [f"5a景区{i}" for i in range(1, 6)]
    # 收窄参数仍可用
    assert len(premium_coverage_gaps(["外滩"], candidates, max_missing=2)) == 2


def test_premium_coverage_gaps_flags_silk_road_component():
    # 2026-11-02 大雁塔事故：丝路点段代表行 tags 只有 unesco_silk_road
    # （无 5a/unesco 字面量）时，白名单披露层同样要点名。
    from app.services.itinerary.coverage import premium_coverage_gaps

    candidates = [
        {"name": "大雁塔大唐芙蓉园景区", "tags": ["unesco_silk_road"]},
        {"name": "昌平区明十三陵景区", "tags": ["unesco_ming_tombs"]},
    ]
    gaps = premium_coverage_gaps(["未央宫遗址"], candidates)
    assert [g["name"] for g in gaps] == ["大雁塔大唐芙蓉园景区", "昌平区明十三陵景区"]
    assert gaps[0]["tags"] == ["unesco_silk_road"]
    assert gaps[1]["tags"] == ["unesco_ming_tombs"]


def test_source_tier_silk_road_component_top_ladder():
    # 串号遗产（unesco_* 点段标）三态（2026-11-08 未央宫案三拍）：
    # 高质（quality≥4.5）=真遗产子项，高过 5A（2026-11-02 大雁塔
    # 事故口径保留；2026-11-13 国际站升首档后 unesco 落梯子 2、
    # 5A 落 3）；无评分/低质=3A 遗址骨架借标登顶的事故面，回落
    # 本源档（5a→3、无名录源→11）。
    from app.services.agent.plan import _source_tier

    assert (
        _source_tier(
            {"source": "relicpark", "tags": ["unesco_silk_road"], "rating": 4.6}
        )
        == 2
    )
    assert (
        _source_tier(
            {"source": "5a", "tags": ["5a", "intl", "unesco_silk_road"], "rating": 4.7}
        )
        == 2
    )
    assert (
        _source_tier(
            {"source": "5a", "tags": ["5a", "unesco_ming_tombs"], "rating": 4.8}
        )
        == 2
    )
    # 无质量背书：回落本源档（未央宫案——relicpark 骨架 11 / 5A 源 3）
    assert _source_tier({"source": "relicpark", "tags": ["unesco_silk_road"]}) == 11
    assert _source_tier({"source": "5a", "tags": ["unesco_ming_tombs"]}) == 3
    assert _source_tier({"source": "5a", "tags": ["unesco_karst"]}) == 3
    assert _source_tier({"source": "5a", "tags": ["5a"]}) == 3
    assert _source_tier({"source": "relicpark", "tags": ["relicpark"]}) == 11
    # 全量世遗本体（裸 unesco）无条件梯子 2
    assert _source_tier({"source": "unesco"}) == 2
    assert _source_tier({"tags": ["unesco"]}) == 2
