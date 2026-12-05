"""同站双卡清扫测试（2026-11-04 全库 268 城 9898 行扫描定稿）。

池内存活 357 对隐患里可规则化的两大族收口：
①「·」复合挂牌族——城墙·碑林历史文化景区(5a_304) vs 西安城墙(intl_0075)
  同日双卡实录（2.18km），含光门城墙遗址博物馆(959m) 同族；闸 2.5km。
②国家考古遗址公园同址族——万寿岩/仰韶村/城头山/大明宫国家考古遗址公园
  vs 同址 文旅小镇/博物馆/旅游景区 行（relicpark 与 4a/5a 多档并存）；
  闸走同馆档 10km（大明宫类园区级跨度）。
反例锁死：物理相邻确非同站（大雁塔 vs 陕历博 ~1km）、同区竞争场所
（温泉对）、0m 坐标债遗址簇（巴音郭楞）、跨区系列名（峨眉山—乐山大佛
分段 vs 独立乐山大佛行 30km 天然拦住）不得误并。
"""

from __future__ import annotations

from app.services.agent.plan import (
    _cand_twin,
    _composite_dup,
    _name_dup,
    _relic_park_dup,
    _substitute_dup,
)


def _c(name, lon, lat, cat="attraction"):
    return {"name": name, "category": cat, "location": {"lon": lon, "lat": lat}}


# --- ① 复合挂牌族 -----------------------------------------------------------


def test_composite_wall_pair():
    """城墙·碑林 vs 西安城墙：段「城墙」命中，2.18km 实录距离过 2.5km 闸。"""
    a = _c("城墙·碑林历史文化景区", 108.9417, 34.2568)
    b = _c("西安城墙", 108.9290, 34.2759)  # 实测 ~2.1km
    assert _composite_dup(a["name"], b["name"]) is True
    assert _cand_twin(a, b) is True


def test_composite_hanguang_museum():
    """含光门城墙遗址博物馆 vs 城墙·碑林：墙上场馆同段命中（959m）。"""
    a = _c("含光门城墙遗址博物馆", 108.9360, 34.2490)
    b = _c("城墙·碑林历史文化景区", 108.9417, 34.2568)
    assert _cand_twin(a, b) is True


def test_composite_geo_gate_blocks_far_series():
    """跨区系列名不并：复合挂牌闸 2.5km，峨眉山锚点 vs 乐山大佛行 ~30km。"""
    a = _c("峨眉山—乐山大佛", 103.4400, 29.5500)  # 世遗系列行锚峨眉山
    b = _c("乐山大佛", 103.7720, 29.5450)  # 实际大佛 ~31km
    assert _cand_twin(a, b) is False


def test_composite_generic_segment_ignored():
    """泛词段不受理：段剥尾巴后为泛词（文化/旅游类）不判同站。"""
    a = _c("甲山·文化", 108.9, 34.2)
    b = _c("乙地文化中心", 108.9, 34.2)
    assert _composite_dup(a["name"], b["name"]) is False


# --- ② 考古遗址公园同址族 ---------------------------------------------------


def test_relic_park_xian_trio():
    """大明宫双卡（relicpark_0054 vs 5a_306 曾同计划在排）：园区级跨度过 10km 闸。"""
    a = _c("大明宫国家考古遗址公园", 108.9510, 34.2850)
    b = _c("大明宫旅游景区", 108.9430, 34.2680)  # 跨园区 ~3km
    assert _relic_park_dup(a["name"], b["name"]) is True
    assert _cand_twin(a, b) is True


def test_relic_park_swept_pairs():
    """清扫实录四对：万寿岩/仰韶/城头山 遗址公园 vs 同址文旅小镇/博物馆/景区。"""
    pairs = [
        ("三明市万寿岩文旅小镇景区", "万寿岩国家考古遗址公园", 806),
        ("仰韶博物馆", "仰韶村国家考古遗址公园", 425),
        ("常德市城头山旅游景区", "城头山国家考古遗址公园", 994),
    ]
    for x, y, _m in pairs:
        assert _name_dup(x, y) is True, (x, y)


def test_relic_park_different_sites_not_merged():
    """不同遗址不并：遗址名 ≥2 字独立，无包含关系不受理。"""
    assert _relic_park_dup("仰韶村国家考古遗址公园", "城头山国家考古遗址公园") is False


# --- 反例：物理相邻确非同站（宁漏勿误） -------------------------------------


def test_huaqing_family_bucket():
    """华清宫/华清池历史更名双挂牌（5a_297 vs intl_0079）同站收桶。"""
    a = _c("华清宫", 109.2120, 34.3620)
    b = _c("临潼区华清池景区", 109.2125, 34.3625)
    assert _cand_twin(a, b) is True


def test_huaqing_family_not_cross_site():
    """家族桶不跨站：华清宫 vs 无关行不误并。"""
    assert _name_dup("华清宫", "骊山风景名胜区") is False


def test_adjacent_distinct_sites_not_merged():
    """大雁塔 vs 陕西历史博物馆 ~1km 但确是两站；城墙·碑林段不命中。"""
    a = _c("大雁塔大唐芙蓉园景区", 108.9640, 34.2180)
    b = _c("陕西历史博物馆", 108.9550, 34.2220)
    assert _cand_twin(a, b) is False


def test_zero_dist_placeholder_cluster_not_merged():
    """巴音郭楞 0m 坐标债遗址簇：不同遗址同名县城锚点，名字通道不命中。"""
    a = _c("阔纳协海尔古城遗址", 86.1500, 41.7600)
    b = _c("霍拉山佛寺遗址", 86.1500, 41.7600)
    assert _cand_twin(a, b) is False


def test_same_area_competing_venues_not_merged():
    """同区竞争场所不并：两家不同温泉度假村 874m。"""
    a = _c("咸宁市楚天瑶池温泉度假村", 114.3220, 29.8410)
    b = _c("咸宁市温泉谷度假区", 114.3290, 29.8480)
    assert _cand_twin(a, b) is False


# --- ③ 组装层/行程级合并入口（_same_visit，2026-11-04 城墙双卡回归）----------


def _wall_cards():
    """城墙双卡实录（会话 26037cd0…，库真身坐标 2.17km）：
    正选 v33=5a_304 城墙·碑林历史文化景区(day4)、后进 v36=lp 西安城墙(day5)。"""
    from app.services.itinerary.models import GeoPoint, VisitItem

    wall_beilin = VisitItem(
        item_id="v33",
        name="城墙·碑林历史文化景区",
        poi_id="5a_304",
        category="attraction",
        city="西安",
        location=GeoPoint(lon=108.94052490245161, lat=34.25687582300908),
        day=4,
    )
    wall_lp = VisitItem(
        item_id="v36",
        name="西安城墙",
        poi_id="lonelyplanet:西安:西安城墙",
        category="attraction",
        city="西安",
        location=GeoPoint(lon=108.947110464377, lat=34.275703457106104),
        day=5,
    )
    return wall_beilin, wall_lp


def test_same_visit_blocks_late_wall_card():
    """正选 5a_304 城墙·碑林已在册，组装层再遇 lp 西安城墙必须并掉。

    行程级唯一入口（_dedupe_visit_keepers / dedupe_plan_visits）走
    _same_visit——2026-11-04 前「·」复合通道只挂在 _name_dup
    （_cand_twin/_dup_blocks_item 池/回填层），_same_visit 漏挂，
    两卡全数过闸同计划双卡。修复后通道齐平：2.17km < 复合闸 2.5km。"""
    from app.services.agent.plan import _dedupe_visit_keepers, _same_visit

    wall_beilin, wall_lp = _wall_cards()
    assert _same_visit(wall_beilin, wall_lp) is True
    keepers, dropped = _dedupe_visit_keepers([wall_beilin, wall_lp])
    assert dropped == ["西安城墙"]
    # 正选留卡：先到先得平手（rank 同分），5a_304 是 selection tier 序先行者
    assert [k.poi_id for k in keepers] == ["5a_304"]


def test_same_visit_relic_park_pair_merged():
    """遗址公园同址族行程级同闸：大明宫遗址公园 vs 大明宫旅游景区
    （跨园区 ~3km < 同馆档 10km）在 VisitItem 层也并。"""
    from app.services.agent.plan import _same_visit
    from app.services.itinerary.models import GeoPoint, VisitItem

    relic = VisitItem(
        item_id="v10",
        name="大明宫国家考古遗址公园",
        category="attraction",
        city="西安",
        location=GeoPoint(lon=108.9510, lat=34.2850),
        day=3,
    )
    tourism = VisitItem(
        item_id="v20",
        name="大明宫旅游景区",
        category="attraction",
        city="西安",
        location=GeoPoint(lon=108.9430, lat=34.2680),
        day=3,
    )
    assert _same_visit(relic, tourism) is True


def test_same_visit_adjacent_distinct_stays_split():
    """反例锁死（行程级）：大雁塔 vs 陕历博 实测 ~1km 相邻但确是两站，
    新挂通道不得误并。"""
    from app.services.agent.plan import _same_visit
    from app.services.itinerary.models import GeoPoint, VisitItem

    dayanta = VisitItem(
        item_id="v11",
        name="大雁塔大唐芙蓉园景区",
        category="attraction",
        city="西安",
        location=GeoPoint(lon=108.974287901949, lat=34.21270457618454),
        day=2,
    )
    shaanxi_museum = VisitItem(
        item_id="v12",
        name="陕西历史博物馆",
        category="museum",
        city="西安",
        location=GeoPoint(lon=108.95507614635606, lat=34.22420108773571),
        day=4,
    )
    assert _same_visit(dayanta, shaanxi_museum) is False


# --- ④ 同体验替代组（2026-11-07 熊猫基地/熊猫谷拍板）------------------------
# 「已经排熊猫基地，就不要排熊猫谷了。两者是替换关系」——同一体验的不同
# 选址，基地↔谷 ~58km 不是同站但互为替代，一次行程只去一处。无地理闸：
# 相距越远越要并，与 2km 保护闸方向相反。


def _cs(name, lon, lat, city, cat="attraction"):
    return {
        "name": name,
        "category": cat,
        "city": city,
        "location": {"lon": lon, "lat": lat},
    }


def _panda_cards():
    from app.services.itinerary.models import GeoPoint, VisitItem

    base = VisitItem(
        item_id="v21",
        name="成都大熊猫繁育研究基地",
        poi_id="amap:成都:熊猫基地",
        category="attraction",
        city="成都",
        location=GeoPoint(lon=104.13953, lat=30.73945),
        day=2,
    )
    valley = VisitItem(
        item_id="v22",
        name="熊猫谷",
        poi_id="amap:成都:熊猫谷",
        category="attraction",
        city="成都",
        location=GeoPoint(lon=103.59896, lat=30.96554),
        day=3,
    )
    return base, valley


def test_substitute_panda_pair_far_apart_is_twin():
    """基地 vs 熊猫谷 ~58km：替代组无地理闸，候选层/行程层都判孪生。"""
    a = _cs("成都大熊猫繁育研究基地", 104.13953, 30.73945, "成都")
    b = _cs("熊猫谷", 103.59896, 30.96554, "成都")
    assert _substitute_dup(a["name"], b["name"], "成都", "成都") is True
    assert _cand_twin(a, b) is True
    from app.services.agent.plan import _dedupe_visit_keepers, _same_visit

    base, valley = _panda_cards()
    assert _same_visit(base, valley) is True
    keepers, dropped = _dedupe_visit_keepers([base, valley])
    assert dropped == ["熊猫谷"]  # 平手先到先得：基地是 selection 序先行者


def test_substitute_same_experience_trio():
    """谷 vs 苑（都江堰中华大熊猫苑(原熊猫乐园)）~7km 同城互斥——
    一次行程只看一次熊猫，三处任两处都不并排。"""
    a = _cs("熊猫谷", 103.59896, 30.96554, "成都")
    b = _cs("都江堰中华大熊猫苑(原熊猫乐园)", 103.59485, 30.89953, "成都")
    assert _cand_twin(a, b) is True


def test_substitute_cross_city_not_blocked():
    """异地同名不误伤：汉中熊猫谷/湘西大熊猫苑与成都基地不互斥。"""
    a = _cs("成都大熊猫繁育研究基地", 104.13953, 30.73945, "成都")
    hz = _cs("熊猫谷", 107.98339, 33.67317, "汉中")
    xx = _cs("湘西凤凰县中华大熊猫苑", 109.51465, 27.96564, "湘西")
    assert _cand_twin(a, hz) is False
    assert _cand_twin(a, xx) is False


def test_substitute_hotels_and_venues_not_hit():
    """酒店挂牌/附属场馆/研学基地/雅安熊猫古城不进替代组：词素不命中。"""
    a = _cs("成都大熊猫繁育研究基地", 104.13953, 30.73945, "成都")
    rows = [
        _cs("京元丽呈酒店(成都熊猫基地店)", 104.11522, 30.74127, "成都", cat="hotel"),
        _cs("熊猫剧院", 104.14484, 30.74649, "成都", cat="entertainment"),
        _cs("熊猫时空馆", 104.14609, 30.73139, "成都"),
        _cs("熊猫小匠研学体验基地", 103.58483, 30.85939, "成都"),
        _cs("熊猫古城景区", 102.81843, 30.36722, "雅安"),
    ]
    for r in rows:
        assert _cand_twin(a, r) is False, r["name"]


def test_dup_blocks_substitute_backfill():
    """回填守卫（晨间保底/借出日回填/干日回填三处统一口径）：行程已有
    基地，保底候选熊猫谷必须被 _dup_blocks_item 拦下，不许补成第二卡。"""
    from app.services.agent.plan import _dup_blocks_item

    base, _valley = _panda_cards()
    cand = {
        "name": "熊猫谷",
        "city": "成都",
        "source_poi_id": "amap:成都:熊猫谷",
        "category": "attraction",
        "location": {"lon": 103.59896, "lat": 30.96554},
    }
    assert _dup_blocks_item(cand, base) is True


# --- ③ 泛化品类替代组（2026-11-07 拍板「类型+距离」泛化产品逻辑） ----------


def test_generic_street_pair_same_city_is_twin():
    """宽窄巷子 vs 春熙路（~2.6km 同城）：citywalk 白名单品类互斥，
    一个行程只走一条街区。"""
    a = _cs("宽窄巷子", 104.05360, 30.66370, "成都", cat="citywalk")
    b = _cs("春熙路", 104.07820, 30.65740, "成都", cat="citywalk")
    assert (
        _substitute_dup(
            a["name"],
            b["name"],
            "成都",
            "成都",
            cat_a="citywalk",
            cat_b="citywalk",
            xy_a=(104.05360, 30.66370),
            xy_b=(104.07820, 30.65740),
        )
        is True
    )
    assert _cand_twin(a, b) is True


def test_generic_street_far_suburb_not_twin():
    """>30km 出城圈不互斥：都江堰古城（~56km）可与成都任一街区并排。"""
    a = _cs("宽窄巷子", 104.05360, 30.66370, "成都", cat="citywalk")
    djy = _cs("都江堰古城", 103.61900, 31.00400, "成都", cat="citywalk")
    assert _cand_twin(a, djy) is False


def test_generic_street_cross_city_not_blocked():
    """跨城组合（成都+重庆联程）不互斥：城闸先于距离闸。"""
    a = _cs("宽窄巷子", 104.05360, 30.66370, "成都", cat="citywalk")
    cq = _cs("洪崖洞民俗风貌区", 106.57830, 29.55820, "重庆", cat="citywalk")
    assert _cand_twin(a, cq) is False


# --- ⑤ 西安钟鼓楼替代组（2026-11-10 拍板「鼓楼和钟楼是 alternative pair，
#     只取其一」）---------------------------------------------------------------
# 钟楼/鼓楼/钟鼓楼博物馆是同一登楼体验的不同行（馆在楼上，登楼即登馆），
# 实测 ~240m 相邻但互为替代——不用地理闸（子串词素在西安商圈词上大面积
# 误伤，改全名精确 + 钟鼓楼双词素同现）。


def test_substitute_belldrum_pair_is_twin():
    """西安钟楼 vs 西安鼓楼（~240m）：替代组命中即孪生，一个行程只登一楼。"""
    a = _cs("西安钟楼", 108.94317, 34.26147, "西安")
    b = _cs("西安鼓楼", 108.94511, 34.26006, "西安")
    assert _substitute_dup(a["name"], b["name"], "西安", "西安") is True
    assert _cand_twin(a, b) is True


def test_substitute_belldrum_museum_row_in_group():
    """钟鼓楼博物馆行同组：馆在楼上，登馆即登楼，防「钟楼+钟鼓楼博物馆」
    双卡；组内互认跨类别（attraction↔museum）precise 同类。"""
    a = _cs("西安钟楼", 108.94317, 34.26147, "西安")
    m = _cs("西安市钟鼓楼博物馆", 108.94400, 34.26070, "西安", cat="museum")
    assert _substitute_dup(a["name"], m["name"], "西安", "西安") is True
    assert _cand_twin(a, m) is True


def test_substitute_belldrum_cross_city_not_blocked():
    """异地同名不误伤：北京鼓楼与西安钟楼不互斥（城市闸）。"""
    a = _cs("西安钟楼", 108.94317, 34.26147, "西安")
    bj = _cs("北京鼓楼", 116.39028, 39.94050, "北京")
    assert _substitute_dup(a["name"], bj["name"], "西安", "北京") is False
    assert _cand_twin(a, bj) is False


def test_substitute_belldrum_merchant_rows_not_hit():
    """商户行不进组：「钟楼」是西安高频商圈词——水盆羊肉(钟楼西一路
    总店)类括号后缀商户行不命中替代组（全名精确 + 双词素同现两道都拦；
    头尾包含型商户名由 containment 闸另行兜底，不在本组口径内）。"""
    a = _cs("西安钟楼", 108.94317, 34.26147, "西安")
    rows = [
        _cs(
            "崇辉澄城水盆羊肉(钟楼西一路总店)", 108.94050, 34.26550, "西安", cat="food"
        ),
        _cs("德发长饺子馆(钟楼店)", 108.94300, 34.26000, "西安", cat="food"),
    ]
    for r in rows:
        assert _cand_twin(a, r) is False, r["name"]


# --- ⑥ 宫宴餐秀替代组（2026-11-10 拍板「同址同类型的宴是 ALTERNATIVE」+
#     「尽量多不同类型的体验」「餐卡可以空白」，当日全库体验性宴行复查
#     定稿）------------------------------------------------------------------
# 体验性宴会/沉浸式餐秀（仿古乐舞伴宴/换装宫宴/一菜一舞餐秀）同城互为
# 替代：一次行程只赴一场，已排组员后其余天同组候选被站级判定拦下，晚餐
# 槽宁空勿重。词素取各城体验宴场馆专名/体验名，普通餐馆名不命中；泛化
# 品类通道不收餐饮，体验性宴只有具名组一个通道。朝代主题不同（唐风 vs
# 楚汉 vs 六朝）或体验不同（宫廷宴 vs 民族长桌宴）不并入，宁缺勿滥。


def test_substitute_tang_banquet_pair_is_twin():
    """御宴宫 vs 长安十二时辰·唐宴（同片区同类型体验宴，均 food 行）：
    具名组无地理闸，候选层判孪生——跨天再排同体验宴被拦，一天一场闸
    不再把同组宴摊到不同天。"""
    a = _cs("御宴宫", 108.97400, 34.21300, "西安", cat="food")
    b = _cs("长安十二时辰·唐宴", 108.96600, 34.21300, "西安", cat="food")
    assert _substitute_dup(a["name"], b["name"], "西安", "西安") is True
    assert _cand_twin(a, b) is True


def test_substitute_tang_banquet_cross_city_not_blocked():
    """异地同名/同词素不误伤：城市闸先于组判定。"""
    a = _cs("御宴宫", 108.97400, 34.21300, "西安", cat="food")
    b = _cs("唐宴", 112.45400, 34.62000, "洛阳", cat="food")
    assert _substitute_dup(a["name"], b["name"], "西安", "洛阳") is False
    assert _cand_twin(a, b) is False


def test_substitute_tang_banquet_regular_restaurants_not_hit():
    """普通餐馆不进组：词素不命中，泡馍/饺子馆行与组内宴互不相干
    （一日三餐天天排是常态，餐饮互斥只认体验性宴专名）。"""
    a = _cs("御宴宫", 108.97400, 34.21300, "西安", cat="food")
    rows = [
        _cs("老孙家泡馍(东关店)", 108.96000, 34.25000, "西安", cat="food"),
        _cs("德发长饺子馆(钟楼店)", 108.94300, 34.26000, "西安", cat="food"),
    ]
    for r in rows:
        assert _cand_twin(a, r) is False, r["name"]


def test_substitute_tang_banquet_and_tower_group_not_crossed():
    """组间不串：唐风宴组（御宴宫）与双塔组（钟楼）互不相干，可并排。"""
    a = _cs("御宴宫", 108.97400, 34.21300, "西安", cat="food")
    b = _cs("西安钟楼", 108.94317, 34.26147, "西安")
    assert _cand_twin(a, b) is False


# --- ⑦ 浦江游览替代组（2026-11-10 全库漏网扫描定稿）--------------------------
# 同一观光航线体验的多船卡/多码头挂牌：同码头 0km 但船名带引号前缀打断
# containment，名字通道全漏——同江同航线互为替代，一行程只乘一次。


def test_substitute_river_cruise_pair_is_twin():
    """浦江游览 vs "水晶公主"号黄浦江游船（同码头 0km 实录）：具名组
    命中即孪生，多船卡/多码头挂牌不再并排。"""
    a = _cs("浦江游览", 121.49000, 31.23000, "上海", cat="entertainment")
    b = _cs('"水晶公主"号黄浦江游船', 121.49000, 31.23000, "上海", cat="entertainment")
    assert _substitute_dup(a["name"], b["name"], "上海", "上海") is True
    assert _cand_twin(a, b) is True


def test_substitute_river_cruise_cross_city_not_blocked():
    """异地同词素不误伤：城市闸先于组判定（浙赣地名「浦江」行不互斥）。"""
    a = _cs("浦江游览", 121.49000, 31.23000, "上海", cat="entertainment")
    b = _cs("浦江游览", 119.89000, 29.46000, "金华", cat="entertainment")
    assert _substitute_dup(a["name"], b["name"], "上海", "金华") is False
    assert _cand_twin(a, b) is False


def test_substitute_river_cruise_unrelated_river_not_hit():
    """异江游船不进组：钱塘江游览与浦江游览是两条航线，词素不命中。"""
    a = _cs("浦江游览", 121.49000, 31.23000, "上海", cat="entertainment")
    b = _cs("钱塘江游览", 120.20000, 30.20000, "杭州", cat="entertainment")
    assert _cand_twin(a, b) is False


def test_museum_not_in_street_group():
    """泛化按类型不按名：武侯祠博物馆（museum）不在街区白名单，与
    春熙路（citywalk）可并排。"""
    a = _cs("成都武侯祠博物馆", 104.04630, 30.64440, "成都", cat="museum")
    b = _cs("春熙路", 104.07820, 30.65740, "成都", cat="citywalk")
    assert _cand_twin(a, b) is False


def test_generic_missing_coords_same_city_judged():
    """候选无坐标（骨架行）：同城即判互斥（宁紧勿松）。"""
    a = {"name": "宽窄巷子", "category": "citywalk", "city": "成都"}
    b = {"name": "春熙路", "category": "citywalk", "city": "成都"}
    assert _cand_twin(a, b) is True


def test_panda_and_street_groups_not_crossed():
    """具名组（熊猫）与泛化组（街区）互不相干：熊猫谷 vs 春熙路可并排。"""
    a = _cs("熊猫谷", 103.59896, 30.96554, "成都", cat="nature")
    b = _cs("春熙路", 104.07820, 30.65740, "成都", cat="citywalk")
    assert _cand_twin(a, b) is False


# --- ⑤ 伞名无坐标降级 + 族卡孪生吸收（2026-11-07 碑林双卡案）----------------
# session be915838 day4 实录：绑定行「西安碑林博物馆」无坐标（坐标要等
# _enrich_parallel 在两道去重之后才补），「城墙·碑林历史文化景区」5A 伞标
# 当族卡——伞形闸全程哑火，双卡并排一天。拍板「先类型二选一，再按距离
# 时间聚合；聚合要把成员显示出来，不许影没」。


def _beilin_anchor() -> dict:
    return {
        "name": "城墙·碑林历史文化景区",
        "city": "西安",
        "category": "attraction",
        "location": {"lon": 108.94052490245161, "lat": 34.25687582300908},
    }


def test_umbrella_no_coords_same_city_morpheme_twin():
    """绑定博物馆行无 location：同城+词素降级判同站（双向）。"""
    from app.services.agent.plan import _umbrella_cand_dup

    m = {"name": "西安碑林博物馆", "city": "西安", "category": "museum"}
    assert _umbrella_cand_dup(_beilin_anchor(), m) is True
    assert _umbrella_cand_dup(m, _beilin_anchor()) is True


def test_umbrella_no_coords_cross_city_or_missing_city_not_twin():
    """缺城/异地不猜：降级闸不跨城放行。"""
    from app.services.agent.plan import _umbrella_cand_dup

    bj = {"name": "西安碑林博物馆", "city": "北京", "category": "museum"}
    bare = {"name": "西安碑林博物馆", "category": "museum"}
    assert _umbrella_cand_dup(_beilin_anchor(), bj) is False
    assert _umbrella_cand_dup(_beilin_anchor(), bare) is False


def test_umbrella_pair_bundle_recognition():
    """组合识别（2026-11-07 终裁「还原多卡连排成组合」）：碑林伞名对判
    同族供跨日捆绑；非伞名对不判族。吸收通道（折卡）已退役。"""
    from app.services.agent.plan import _umbrella_specs_bundle

    bound = {"name": "西安碑林博物馆", "city": "西安", "category": "museum"}
    assert _umbrella_specs_bundle(_beilin_anchor(), bound) is True
    dayanta = {
        "name": "大雁塔大唐芙蓉园景区",
        "city": "西安",
        "category": "attraction",
        "location": {"lon": 108.9640, "lat": 34.2180},
    }
    shaanxi = {"name": "陕西历史博物馆", "city": "西安", "category": "museum"}
    assert _umbrella_specs_bundle(dayanta, shaanxi) is False


def test_same_visit_umbrella_pair_not_merged():
    """行程级（2026-11-07 终裁）：博物馆卡 vs 伞形景区卡不再判同站——
    伞名 visit 去重通道已退役，两卡并存（必去标各随各卡）。"""
    from app.services.agent.plan import _dedupe_visit_keepers, _same_visit
    from app.services.itinerary.models import GeoPoint, VisitItem

    museum = VisitItem(
        item_id="vm",
        name="西安碑林博物馆",
        poi_id="m1_1c7b3030b03e",
        category="museum",
        city="西安",
        location=None,
        day=4,
    )
    fam = VisitItem(
        item_id="vf",
        name="城墙·碑林历史文化景区",
        poi_id="5a_304",
        category="attraction",
        city="西安",
        location=GeoPoint(lon=108.94052490245161, lat=34.25687582300908),
        day=4,
        must=True,
    )
    assert _same_visit(museum, fam) is False
    keepers, dropped = _dedupe_visit_keepers([museum, fam])
    assert dropped == []
    assert {k.poi_id for k in keepers} == {"m1_1c7b3030b03e", "5a_304"}


def test_dup_blocks_beilin_museum_backfill():
    """回填守卫挂伞名通道：行程已有城墙·碑林族卡，保底候选碑林博物馆
    （无坐标绑定行形态）必须被拦，不许补成第二卡。"""
    from app.services.agent.plan import _dup_blocks_item
    from app.services.itinerary.models import GeoPoint, VisitItem

    fam = VisitItem(
        item_id="vf",
        name="城墙·碑林历史文化景区",
        poi_id="5a_304",
        category="attraction",
        city="西安",
        location=GeoPoint(lon=108.94052490245161, lat=34.25687582300908),
        day=4,
    )
    cand = {
        "name": "西安碑林博物馆",
        "city": "西安",
        "source_poi_id": "m1_1c7b3030b03e",
        "category": "museum",
    }
    assert _dup_blocks_item(cand, fam) is True


# --- ⑥ 伞名近邻捆绑同日（2026-11-07 终裁「还原多卡连排成组合」）----------
# 碑林博物馆和城墙·碑林景区两卡并存、判同族半径 5km；跨日的伞名对
# 拉回同日连排（不再折卡）。


def _anchor_at(lon: float) -> dict:
    s = _beilin_anchor()
    s["location"] = {"lon": lon, "lat": 34.25687582300908}
    return s


def test_bundle_specs_coords_within_5km():
    """词素+坐标 ≤5km 判捆绑（同闸 2km 的放宽档）。"""
    from app.services.agent.plan import _umbrella_specs_bundle

    near = {
        "name": "西安碑林博物馆",
        "city": "西安",
        "category": "museum",
        "location": {"lon": 108.9550, "lat": 34.2560},  # ~1.3km
    }
    assert _umbrella_specs_bundle(_beilin_anchor(), near) is True


def test_bundle_specs_coords_beyond_5km_not_bundle():
    """>5km 同城词素对不捆绑（异地选址维持互斥原语义）。"""
    from app.services.agent.plan import _umbrella_specs_bundle

    far = {
        "name": "西安碑林博物馆",
        "city": "西安",
        "category": "museum",
        "location": {"lon": 109.0400, "lat": 34.2560},  # ~9km
    }
    assert _umbrella_specs_bundle(_beilin_anchor(), far) is False


def test_bundle_specs_no_coords_same_city_and_cross_city():
    """无坐标走同城+词素降级（与伞名闸同口径）；跨城不猜。"""
    from app.services.agent.plan import _umbrella_specs_bundle

    bound = {"name": "西安碑林博物馆", "city": "西安", "category": "museum"}
    bj = {"name": "西安碑林博物馆", "city": "北京", "category": "museum"}
    assert _umbrella_specs_bundle(_beilin_anchor(), bound) is True
    assert _umbrella_specs_bundle(_beilin_anchor(), bj) is False


def test_bundle_pulls_cross_day_pair_to_must_keeper_day():
    """跨日捆绑：必去碑林博物馆（day3，无坐标）是 keeper，城墙·碑林
    （day2）拉回 day3——两卡并存同日连排。"""
    from app.services.agent.plan import _bundle_umbrella_spec_days

    museum = {"name": "西安碑林博物馆", "city": "西安", "category": "museum", "day": 3}
    museum["must"] = True
    anchor = _beilin_anchor()
    anchor["day"] = 2
    anchor["must"] = False
    notes = _bundle_umbrella_spec_days(
        [museum, anchor], {"西安碑林博物馆": {"source_poi_id": "m1_x"}}
    )
    assert notes == ["城墙·碑林历史文化景区→西安碑林博物馆"]
    assert anchor["day"] == 3
    assert museum["day"] == 3


def test_bundle_same_day_pair_untouched():
    """同日对不动（两卡并存连排），无披露。"""
    from app.services.agent.plan import _bundle_umbrella_spec_days

    museum = {"name": "西安碑林博物馆", "city": "西安", "category": "museum", "day": 3}
    anchor = _beilin_anchor()
    anchor["day"] = 3
    notes = _bundle_umbrella_spec_days([museum, anchor], {})
    assert notes == []
    assert anchor["day"] == 3


def test_bundle_beyond_5km_days_untouched():
    """>5km 不拉日：异地选址各排各天，互斥闸原语义接管。"""
    from app.services.agent.plan import _bundle_umbrella_spec_days

    museum = {
        "name": "西安碑林博物馆",
        "city": "西安",
        "category": "museum",
        "day": 3,
        "location": {"lon": 109.0400, "lat": 34.2560},
    }
    anchor = _beilin_anchor()
    anchor["day"] = 2
    notes = _bundle_umbrella_spec_days([museum, anchor], {})
    assert notes == []
    assert museum["day"] == 3
    assert anchor["day"] == 2


def test_bundle_cross_city_days_untouched():
    """跨城词素对不捆绑（城闸先行）。"""
    from app.services.agent.plan import _bundle_umbrella_spec_days

    bj = {
        "name": "西安碑林博物馆",
        "city": "北京",
        "category": "museum",
        "day": 3,
    }
    anchor = _beilin_anchor()
    anchor["day"] = 2
    notes = _bundle_umbrella_spec_days([bj, anchor], {})
    assert notes == []
    assert bj["day"] == 3
    assert anchor["day"] == 2


# --- ⑧ 慕田峪↔八达岭长城替代组（2026-12-05 用户拍板「两段长城应该互斥，
#     不能排在一起」）--------------------------------------------------------
# 同城两段长城是同一「登长城」体验的两个选址（直线 ~60km，远超泛化 30km
# 闸），用户未指定优先正主：组内按评分/梯队/先到先得裁决，一次行程只留一处。


def _great_wall_cards():
    from app.services.itinerary.models import GeoPoint, VisitItem

    mutianyu = VisitItem(
        item_id="v-mty",
        name="慕田峪长城",
        category="historic",
        city="北京",
        location=GeoPoint(lon=116.568, lat=40.432),
        day=2,
    )
    badaling = VisitItem(
        item_id="v-bdl",
        name="八达岭长城",
        category="historic",
        city="北京",
        location=GeoPoint(lon=116.016, lat=40.356),
        day=3,
    )
    return mutianyu, badaling


def test_substitute_great_wall_pair_is_twin():
    """慕田峪 vs 八达岭 ~60km：替代组无地理闸，候选层/行程层都判孪生。"""
    a = _cs("慕田峪长城", 116.568, 40.432, "北京", cat="historic")
    b = _cs("八达岭长城", 116.016, 40.356, "北京", cat="historic")
    assert _substitute_dup(a["name"], b["name"], "北京", "北京") is True
    assert _cand_twin(a, b) is True

    from app.services.agent.plan import _dedupe_visit_keepers, _same_visit

    mutianyu, badaling = _great_wall_cards()
    assert _same_visit(mutianyu, badaling) is True
    keepers, dropped = _dedupe_visit_keepers([mutianyu, badaling])
    assert len(keepers) == 1
    assert dropped == ["八达岭长城"]  # 平手先到先得：慕田峪 selection 序先行


def test_substitute_great_wall_suffix_variants():
    """带「景区/旅游区」尾缀的挂牌行归一后同样命中组内互斥。"""
    assert _substitute_dup("慕田峪长城旅游区", "八达岭长城景区", "北京", "北京")


def test_substitute_great_wall_cross_city_not_blocked():
    """异地同名不误伤（城市闸先行）。"""
    a = _cs("慕田峪长城", 116.568, 40.432, "北京", cat="historic")
    other = _cs("八达岭长城", 116.016, 40.356, "河北", cat="historic")
    assert _substitute_dup(a["name"], other["name"], "北京", "河北") is False
    assert _cand_twin(a, other) is False


def test_substitute_great_wall_only_exact_sites_in_group():
    """其余长城段/附属场馆/餐住行不入组——用户只点名这两段，不扩张。"""
    from app.services.agent.plan import _substitute_group

    a = _cs("慕田峪长城", 116.568, 40.432, "北京", cat="historic")
    assert _substitute_group("慕田峪长城") == "greatwall"
    assert _substitute_group("八达岭长城") == "greatwall"
    for name, cat in [
        ("八达岭古长城(残长城)", "historic"),
        ("八达岭水关长城景区", "historic"),
        ("八达岭野生动物世界", "theme_park"),
        ("慕田峪长城索道滑道", "attraction"),
        ("北京慕田峪长城酒店", "hotel"),
        ("居庸关长城", "historic"),
        ("司马台长城", "historic"),
        ("箭扣长城", "historic"),
        ("黄花城水长城", "historic"),
        ("长城", "historic"),
    ]:
        assert _substitute_group(name, cat) is None, name
        assert _cand_twin(a, _cs(name, 116.2, 40.4, "北京", cat=cat)) is False, name


def test_substitute_great_wall_delivery_dedupe_across_days():
    """交付闸：两段长城同排两天时 dedupe_plan_visits 必合并掉后一段。"""
    from app.services.agent.plan import dedupe_plan_visits
    from app.services.itinerary.models import DayPlan, ItineraryPlan

    mutianyu, badaling = _great_wall_cards()
    plan = ItineraryPlan(
        itinerary_id="it_greatwall_test",
        cities=["北京"],
        days=[
            DayPlan(day=2, base_city="北京", items=[mutianyu]),
            DayPlan(day=3, base_city="北京", items=[badaling]),
        ],
    )
    assert dedupe_plan_visits(plan) == ["八达岭长城"]
    remaining = [i.name for d in plan.days for i in d.items]
    assert remaining == ["慕田峪长城"]


# --- ⑨ 景点确认卡互斥闸（2026-12-05 二令「site card 同时挂慕田峪/八达岭/
#     长城」）：生成前秒级候选卡、备选面、心愿面、已排面统一走
#     _site_card_exclusive，替代组不再只在站级/交付级生效。---------------


def _wall_card_store():
    class Store:
        ROWS = [
            {"name": n, "city": "北京", "category": "historic"}
            for n in (
                "慕田峪长城",
                "八达岭长城",
                "长城",
                "八达岭慕田峪长城旅游区",
                "居庸关长城",
            )
        ]

        def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
            return [dict(r) for r in self.ROWS if r["city"] == city][:limit]

        def display_names_en(self, names):
            return {}

        def candidate_by_name(self, city, name):
            return None

        def match_text_names(self, city, text, *, limit=8):
            return []

        def nonactive_names(self, city):
            return set()

    return Store()


def test_site_card_exclusive_predicate():
    """同实体/同具名替代组互斥；异地、其余长城段不误伤。"""
    from app.services.agent.plan import _site_card_exclusive

    def x(a, b, ca="北京", cb="北京"):
        return _site_card_exclusive(a, b, city_a=ca, city_b=cb)

    assert x("慕田峪长城", "八达岭长城") is True
    assert x("慕田峪长城", "八达岭慕田峪长城旅游区") is True
    assert x("慕田峪长城", "长城") is True
    assert x("慕田峪长城", "八达岭长城", cb="河北") is False
    assert x("慕田峪长城", "居庸关长城") is False


def test_preconfirm_site_card_great_wall_only_one():
    """生成前卡：三段长城 + 合并挂牌行只留首位的慕田峪，备选面也不冒其余。"""
    from app.services.agent.plan import PlanningAgent, PlanSession

    agent = PlanningAgent(None, poi_details=_wall_card_store())
    agent._trip_items = None
    session = PlanSession(
        session_id="s-greatwall-card",
        device_id="d",
        cities=["北京"],
        days=2,
        confirm_sites=True,
    )
    assert agent.open_site_list_preconfirm(session) is True
    walls = {"慕田峪长城", "八达岭长城", "长城", "八达岭慕田峪长城旅游区"}
    assert [n for n in session.pending_sites if n in walls] == ["慕田峪长城"]
    alts = session.pending_site_alts.get("北京", [])
    assert not (set(alts) & walls)
    assert "居庸关长城" in session.pending_sites  # 未点名的其它长城段照常可亮


def test_site_list_alts_great_wall_exclusive_against_planned():
    """备选面：已排慕田峪时八达岭/泛行/合并挂牌全不出 chip。"""
    from app.services.agent.plan import PlanningAgent, PlanSession

    agent = PlanningAgent(None, poi_details=_wall_card_store())
    agent._trip_items = None
    session = PlanSession(
        session_id="s-greatwall-alts", device_id="d", cities=["北京"], days=1
    )
    assert agent._site_list_alts(session, {"北京": ["慕田峪长城"]}) == {
        "北京": ["居庸关长城"]
    }


def test_plan_site_card_group_merges_great_wall():
    """已排面（老会话/引擎残留）：同卡只亮一处长城。"""
    from app.services.itinerary.models import DayPlan, ItineraryPlan
    from app.services.trip_orchestrator.rounds import _plan_site_names_by_city

    mutianyu, badaling = _great_wall_cards()
    plan = ItineraryPlan(
        itinerary_id="it-greatwall-card",
        cities=["北京"],
        days=[
            DayPlan(day=1, base_city="北京", items=[mutianyu]),
            DayPlan(day=2, base_city="北京", items=[badaling]),
        ],
    )
    assert _plan_site_names_by_city(plan) == {"北京": ["慕田峪长城"]}


# --- ⑩ 一城一个博物馆（2026-12-05 用户令「current planning 西安 should not
#     have both 西安博物馆/陕西历史博物馆/秦始皇帝陵博物院」）：同城博物馆
#     在确认卡候选/备选/心愿/已排四面都只留一个，跨城博物馆不互杀。--------


def _museum_card_store():
    class Store:
        ROWS = [
            {"name": n, "city": "西安", "category": c}
            for n, c in (
                ("秦始皇帝陵博物院", "attraction"),  # 5A 挂牌行，靠 name 尾词
                ("陕西历史博物馆", "museum"),
                ("西安博物院", "museum"),
                ("陕西自然博物馆", "museum"),
                ("大雁塔", "historic"),
            )
        ] + [
            {"name": "故宫博物院", "city": "北京", "category": "museum"},
            {"name": "中国国家博物馆", "city": "北京", "category": "museum"},
        ]

        def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
            return [dict(r) for r in self.ROWS if r["city"] == city][:limit]

        def display_names_en(self, names):
            return {}

        def candidate_by_name(self, city, name):
            return None

        def match_text_names(self, city, text, *, limit=8):
            return []

        def nonactive_names(self, city):
            return set()

    return Store()


def test_site_card_exclusive_museum_same_city_only():
    """同城博物馆互斥；跨城不误杀；博物馆 vs 非博物馆不误杀。"""
    from app.services.agent.plan import _site_card_exclusive

    def x(a, b, ca="西安", cb="西安", cata=None, catb=None):
        return _site_card_exclusive(a, b, city_a=ca, city_b=cb, cat_a=cata, cat_b=catb)

    assert (
        x("陕西历史博物馆", "秦始皇帝陵博物院", cata="museum", catb="attraction")
        is True
    )
    assert x("陕西历史博物馆", "西安博物院", cata="museum", catb="museum") is True
    assert x("陕西历史博物馆", "故宫博物院", cb="北京", cata="museum") is False
    assert x("陕西历史博物馆", "大雁塔", cata="museum", catb="historic") is False
    # 城市任一侧未知则放行（跨城 must_visit 不误杀本地候选）
    assert x("陕西历史博物馆", "故宫博物院", cb="", cata="museum") is False


def test_preconfirm_site_card_one_museum_per_city():
    """生成前卡：西安四家博物馆只留首位，北京两家只留首位；非馆点照常。"""
    from app.services.agent.plan import PlanningAgent, PlanSession

    agent = PlanningAgent(None, poi_details=_museum_card_store())
    agent._trip_items = None
    session = PlanSession(
        session_id="s-museum-card",
        device_id="d",
        cities=["西安", "北京"],
        days=2,
        confirm_sites=True,
    )
    assert agent.open_site_list_preconfirm(session) is True
    xian_museums = {
        "陕西历史博物馆",
        "秦始皇帝陵博物院",
        "西安博物院",
        "陕西自然博物馆",
    }
    beijing_museums = {"故宫博物院", "中国国家博物馆"}
    assert len([n for n in session.pending_sites if n in xian_museums]) == 1
    assert len([n for n in session.pending_sites if n in beijing_museums]) == 1
    assert "大雁塔" in session.pending_sites  # 非博物馆点照常可亮


def test_site_list_alts_one_museum_per_city():
    """备选面：已排陕历博时，其余西安博物馆/跨城故宫都不作 chip。"""
    from app.services.agent.plan import PlanningAgent, PlanSession

    agent = PlanningAgent(None, poi_details=_museum_card_store())
    agent._trip_items = None
    session = PlanSession(
        session_id="s-museum-alts", device_id="d", cities=["西安"], days=1
    )
    assert agent._site_list_alts(session, {"西安": ["陕西历史博物馆"]}) == {
        "西安": ["大雁塔"]
    }


def test_plan_site_card_group_one_museum_per_city():
    """已排面（老会话/引擎残留）：同城三家博物馆只亮先到的那家。"""
    from app.services.itinerary.models import DayPlan, ItineraryPlan, VisitItem
    from app.services.trip_orchestrator.rounds import _plan_site_names_by_city

    def card(name, city, category):
        return VisitItem(
            item_id="s-" + name,
            name=name,
            city=city,
            category=category,
            day=1,
        )

    plan = ItineraryPlan(
        itinerary_id="it-museum-card",
        cities=["西安"],
        days=[
            DayPlan(
                day=1,
                base_city="西安",
                items=[
                    card("陕西历史博物馆", "西安", "museum"),
                    card("西安博物院", "西安", "museum"),
                    card("秦始皇帝陵博物院", "西安", "attraction"),
                ],
            )
        ],
    )
    assert _plan_site_names_by_city(plan) == {"西安": ["陕西历史博物馆"]}
