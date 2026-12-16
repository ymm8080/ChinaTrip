"""PoiDetailStore + daily refresh job chain tests (v2.4.4, no network)."""

import asyncio

from app.jobs.refresh_pois import refresh_pois
from app.services.amap_client import AmapQuotaExhaustedError
from app.services.poi_details import PoiDetailStore


def test_store_memory_roundtrip():
    store = PoiDetailStore()  # no session factory → memory mode
    assert store.get("B1") is None
    assert store.upsert(
        "B1",
        city="重庆",
        name="洪崖洞",
        opening_hours="全年全天开放",
        hours_source="ctrip",
    )
    got = store.get("B1")
    assert got["opening_hours"] == "全年全天开放"
    assert got["hours_source"] == "ctrip"
    assert got["city"] == "重庆"


def test_store_get_by_name_after_append():
    store = PoiDetailStore()
    store.upsert(
        "ctrip:重庆:洪崖洞",
        city="重庆",
        name="洪崖洞",
        source="ctrip",
        opening_hours="全年全天开放",
        hours_source="ctrip",
    )
    got = store.get_by_name("重庆市", "洪崖洞")
    assert got is not None and got["poi_id"] == "ctrip:重庆:洪崖洞"
    assert got["opening_hours"] == "全年全天开放"
    assert store.get_by_name("重庆", "不存在") is None


def test_store_db_failure_keeps_memory():
    def bad_factory():
        raise RuntimeError("db down")

    store = PoiDetailStore(session_factory=bad_factory)
    assert store.ping() is False
    assert store.upsert(
        "B2", city="c", name="n", opening_hours="h", hours_source="ctrip"
    )
    assert store.get("B2")["opening_hours"] == "h"


class FakeCtrip:
    """0009 接口：detail_fields_for 返回全字段 dict。"""

    def __init__(self):
        self.calls = []

    async def detail_fields_for(self, city, name):
        self.calls.append((city, name))
        return {
            "opening_hours": "全年全天开放",
            "suggested_duration_min": 210,
            "rating": 4.7,
            "rating_count": 16000,
            "review_tags": ["亲子同乐"],
            "ticket_price_min": 24,
            "ticket_price_max": None,
        }


class FakeAmap:
    def __init__(self, detail_hours="09:00-17:00", search_hours="09:00-21:00"):
        self.detail_calls = []
        self.search_calls = []
        self._detail_hours = detail_hours
        self._search_hours = search_hours

    async def place_hours(self, poi_id):
        self.detail_calls.append(poi_id)
        return {
            "opening_hours": self._detail_hours,
            "rating": None,
            "address": "某路1号",
        }

    async def search_hours(self, keyword, city=None, location=None):
        self.search_calls.append((keyword, city, location))
        return {
            "opening_hours": self._search_hours,
            "rating": None,
            "matched": keyword,
            "address": None,
        }


def test_refresh_chain_ctrip_first_and_wins():
    store = PoiDetailStore()
    store.upsert("B1", city="重庆", name="景点A")
    store.upsert("B2", city="重庆", name="景点B")
    ctrip = FakeCtrip()
    amap = FakeAmap()
    stats = asyncio.run(refresh_pois(store, ctrip, amap, limit=10))
    assert stats["total"] == 2 and stats["ctrip"] == 2
    # 携程先：amap 从未被问询
    assert ctrip.calls == [("重庆", "景点A"), ("重庆", "景点B")]
    assert amap.detail_calls == [] and amap.search_calls == []
    got = store.get("B1")
    assert got["opening_hours"] == "全年全天开放"
    assert got["hours_source"] == "ctrip"
    # 0009 富化字段随链写回（内存态同键）
    assert got.get("suggested_duration_min") == 210
    assert got.get("rating") == 4.7
    assert got.get("rating_count") == 16000
    assert got.get("review_tags") == ["亲子同乐"]
    assert got.get("ticket_price_min") == 24


def test_refresh_falls_to_v5_detail_then_search_not_needed():
    store = PoiDetailStore()
    store.upsert("B9", city="重庆", name="景点C")
    amap = FakeAmap()
    stats = asyncio.run(refresh_pois(store, _NullCtrip(), amap, limit=10))
    assert stats["amap_v5_detail"] == 1 and stats["amap_v5_search"] == 0
    assert amap.search_calls == []  # detail 命中 → 关键词搜索不触发
    got = store.get("B9")
    assert got["opening_hours"] == "09:00-17:00"
    assert got["address"] == "某路1号"


def test_refresh_search_is_final_amap_fallback():
    store = PoiDetailStore()
    store.upsert("B7", city="重庆", name="景点D")
    amap = FakeAmap(detail_hours=None)  # detail 无数据
    stats = asyncio.run(refresh_pois(store, _NullCtrip(), amap, limit=10))
    assert stats["amap_v5_search"] == 1
    assert store.get("B7")["opening_hours"] == "09:00-21:00"
    assert store.get("B7")["hours_source"] == "amap_v5_search"
    # location 透传（无坐标行 None；有坐标行 "lon,lat" 供 around 降级）
    assert amap.search_calls == [("景点D", "重庆", None)]


def test_refresh_miss_cools_down_without_writing_hours():
    store = PoiDetailStore()
    store.upsert("B8", city="重庆", name="景点E")
    stats = asyncio.run(refresh_pois(store, _NullCtrip(), None, limit=10))
    assert stats["miss"] == 1 and stats["miss_cooldown"] == 1
    got = store.get("B8")
    assert got.get("opening_hours") is None  # 冷却不写 hours
    assert got.get("hours_source") is None
    assert store.stale_pois() == []  # 盖戳后 30 天窗口内不再回源（一行一月）


class _AddressOnlyAmap:
    """detail/search 都给不出 hours、仅 search 带回地址（开放型点位）。"""

    async def place_hours(self, poi_id):
        return None

    async def search_hours(self, keyword, city=None, location=None):
        return {"opening_hours": None, "rating": None, "address": "某路2号"}


def test_refresh_address_only_persists_when_hours_miss():
    """hours 全链未命中但地址到手：地址落库 + 冷却戳，不随 hours 丢
    （2026-10-28 月刷侧同款丢弃修复——行程单地址不显示根因之二）。"""
    store = PoiDetailStore()
    store.upsert("B6", city="重庆", name="景点F")
    stats = asyncio.run(refresh_pois(store, _NullCtrip(), _AddressOnlyAmap(), limit=10))
    assert stats["address_only"] == 1
    got = store.get("B6")
    assert got["address"] == "某路2号"
    assert not got.get("opening_hours") and not got.get("hours_source")
    assert store.stale_pois() == []  # 冷却戳仍生效，不烧下轮


class _VenueHoursAmap:
    """detail/search 只带回场馆开放时间（图商口径）。"""

    async def place_hours(self, poi_id):
        return None

    async def search_hours(self, keyword, city=None, location=None):
        return {"opening_hours": "09:00-17:00", "rating": None, "address": "某路1号"}


def test_refresh_show_hours_guard_20261107():
    """hours_source='show' 行护闸：人工场次不被图商开放时间覆写；
    地址照常落库、冷却戳照盖（2026-11-07，04 种子场次保护）。"""
    store = PoiDetailStore()
    store.upsert(
        "S1",
        city="西安",
        name="《长恨歌》演出",
        source="show",
        opening_hours="仅夜场（约20:10/21:35两场）",
        hours_source="show",
    )
    store.get("S1")["hours_updated_at"] = None  # 手模拟 30 天窗满，进 stale 窗口
    stats = asyncio.run(refresh_pois(store, _NullCtrip(), _VenueHoursAmap(), limit=10))
    got = store.get("S1")
    assert stats["address_only"] == 1  # hours 抑制后走 address 分支
    assert got["opening_hours"] == "仅夜场（约20:10/21:35两场）"
    assert got["hours_source"] == "show"
    assert got["address"] == "某路1号"  # 地址/富化照常
    assert store.stale_pois() == []  # 抑制后仍盖冷却戳，不烧下轮


def test_stale_pois_returns_amap_location_string():
    store = PoiDetailStore()
    store.upsert("L1", city="重庆", name="有坐标", location=(106.578, 29.5628))
    store.upsert("L2", city="重庆", name="无坐标")
    rows = {t[0]: t for t in store.stale_pois()}
    assert rows["L1"][4] == "106.578,29.5628"
    assert rows["L2"][4] is None


class _PickCtrip:
    """按名称给 hours 的携程 stub：quota 熔断下携程链必须照跑。"""

    def __init__(self, hits):
        self._hits = hits
        self.calls = []

    async def detail_fields_for(self, city, name):
        self.calls.append(name)
        hours = self._hits.get(name)
        return {"opening_hours": hours} if hours else None


class _QuotaAmap(FakeAmap):
    async def place_hours(self, poi_id):
        self.detail_calls.append(poi_id)
        raise AmapQuotaExhaustedError("10021: USER_DAILY_QUERY_OVER_LIMIT")


def test_refresh_quota_exhausted_fails_fast_ctrip_keeps_running():
    store = PoiDetailStore()
    store.upsert("A1", city="重庆", name="甲景点")
    store.upsert("A2", city="重庆", name="乙景点")
    store.upsert("A3", city="重庆", name="丙景点")
    ctrip = _PickCtrip({"乙景点": "09:00-18:00"})
    amap = _QuotaAmap()
    stats = asyncio.run(refresh_pois(store, ctrip, amap, limit=10))
    assert stats["amap_quota_exhausted"] is True
    assert stats["amap_v5_detail"] == 0 and stats["amap_v5_search"] == 0
    assert stats["ctrip"] == 1  # 携程链不被熔断
    assert ctrip.calls == ["甲景点", "乙景点", "丙景点"]
    assert amap.detail_calls == ["A1"] and amap.search_calls == []
    assert stats["amap_skipped"] == 3  # 甲链③ + 丙链② + 丙链③
    assert stats["miss"] == 2 and stats["miss_cooldown"] == 2


class _NullCtrip:
    async def detail_fields_for(self, city, name):
        return None


def test_db_down_latch_skips_subsequent_attempts(monkeypatch):
    """2026-10-20 latency fix: one failed connect latches DB attempts
    off for the cooldown — a down docker db costs ONE connect_timeout
    stall, not one per call; memory keeps serving and ping() clears
    the latch."""
    import app.services.poi_details as mod

    class DownFactory:
        def __init__(self):
            self.calls = 0

        def __call__(self):
            self.calls += 1
            raise RuntimeError("connection refused")

    down = DownFactory()
    store = mod.PoiDetailStore(session_factory=down)
    # cooldown patched BEFORE the first failure (the deadline is
    # computed at failure time from the then-current constant).
    # 30s 而非更短的 0.05s：抑制窗断言要求首败到第二次 get 的间隔落在
    # 冷却窗内——0.05s 在满载测试进程里会被调度/GC 抖动击穿（2026-10-28
    # 全量跑偶发 down.calls==2）；30s 留足余量。
    monkeypatch.setattr(mod, "_DB_DOWN_COOLDOWN_SECONDS", 30.0)
    monkeypatch.setattr(mod, "_DB_DOWN_EMPTY_RETRY_SECONDS", 30.0)
    assert store.get("B001") is None  # stall once, then memory
    store.upsert("B001", name="豫园", opening_hours="09:00-17:00")
    assert store.get("B001")["opening_hours"] == "09:00-17:00"
    assert down.calls == 1, "latch must suppress the second DB attempt"

    # cooldown expiry: attempts resume (and fail → memory still wins).
    # 直接回拨 deadline，不赌真实睡眠时长。
    import time as _time

    store._db_down_until = _time.monotonic() - 0.01
    assert store.get("B001")["opening_hours"] == "09:00-17:00"
    assert down.calls == 2


def test_db_down_empty_memory_short_cooldown_and_degraded_flag():
    """2026-10-25 占位事故修复：空内存失败走短冷却档（不再 5 分钟空
    候选窗口）；有数据仍走 300s 长档；无 DB 部署不算降级。"""
    import time as _time

    import app.services.poi_details as mod

    class DownFactory:
        def __call__(self):
            raise RuntimeError("connection refused")

    empty = mod.PoiDetailStore(session_factory=DownFactory())
    assert empty.top_pois_in_city("苏州") == []
    wait = empty._db_down_until - _time.monotonic()
    assert wait <= mod._DB_DOWN_EMPTY_RETRY_SECONDS
    assert wait < mod._DB_DOWN_COOLDOWN_SECONDS
    assert empty.db_degraded()

    loaded = mod.PoiDetailStore(session_factory=DownFactory())
    loaded.upsert("B1", city="苏州", name="拙政园")
    loaded._note_db_failure()
    wait_loaded = loaded._db_down_until - _time.monotonic()
    assert wait_loaded > mod._DB_DOWN_EMPTY_RETRY_SECONDS

    no_db = mod.PoiDetailStore(session_factory=None)
    assert not no_db.db_degraded()


def test_top_pois_tier_priority_5a_over_raw_rating():
    """2026-10-25 用户拍板 unesco>5A>4A>3A：名单行与名单互含命中行压过
    裸高分边缘点（城市阳台事件），tier 标签注入候选 tags 供 LLM 同享。"""
    store = PoiDetailStore()
    store.upsert("A1", city="杭州", name="城市阳台", rating=4.8)
    store.upsert("A2", city="杭州", name="灵隐飞来峰景区", rating=4.6)
    store.upsert("A3", city="杭州", name="灵隐飞来峰", source="5a")
    store.upsert("A4", city="杭州", name="杭州西湖文化景观", source="unesco")
    top = store.top_pois_in_city("杭州")
    names = [h["name"] for h in top]
    assert names.index("杭州西湖文化景观") < names.index("城市阳台")
    assert names.index("灵隐飞来峰景区") < names.index("城市阳台")
    by_name = {h["name"]: h for h in top}
    assert "5a" in by_name["灵隐飞来峰景区"]["tags"]


def test_top_pois_intl_pick_tier_over_raw_rating():
    """2026-10-25 intl 种子（原与 5A 同档；2026-11-03 名录序降为独立
    国际网站档 tier 2）：TA/LP 人气榜行压过裸高分边缘点，
    标签注入打 intl 而非 5a。"""
    store = PoiDetailStore()
    store.upsert("A1", city="上海", name="武康路", rating=4.3)
    store.upsert("A2", city="上海", name="城市边缘点", rating=4.8)
    store._memory["A1"]["tags"] = ["intl", "lp"]
    top = store.top_pois_in_city("上海")
    names = [h["name"] for h in top]
    assert names.index("武康路") < names.index("城市边缘点")
    tags = {h["name"]: h["tags"] for h in top}
    assert "intl" in tags["武康路"]
    assert "5a" not in tags["武康路"]


def test_top_pois_injected_tier_tag_respects_source_order():
    """2026-11-03 名录序打标序（取代 2026-10-26「国外榜单放前」）：读路径
    注入的 unesco 排最前（unesco 族最先），仍不垫到其它标签（如博物馆
    分级）后面。"""
    store = PoiDetailStore()
    store.upsert("A1", city="北京", name="故宫博物院", rating=4.5)
    store._memory["A1"]["source"] = "unesco"
    store._memory["A1"]["tags"] = ["ta", "lp", "intl", "国家一级博物馆"]
    top = store.top_pois_in_city("北京")
    tags = next(h["tags"] for h in top if h["name"] == "故宫博物院")
    assert tags[:3] == ["unesco", "ta", "lp"]
    assert tags.index("unesco") < tags.index("国家一级博物馆")


# --- 0009：top_pois_in_city 确定性排序（内存态） ---


def test_top_pois_in_city_orders_by_quality_and_keeps_tag_rows():
    store = PoiDetailStore()
    store.upsert(
        "P1",
        city="重庆",
        name="评分高点评多",
        category="attraction",
        rating=4.8,
        rating_count=10000,
        location=(106.5, 29.5),
    )
    store.upsert(
        "P2",
        city="重庆",
        name="评分同但点评少",
        category="attraction",
        rating=4.8,
        rating_count=100,
        location=(106.5, 29.5),
    )
    store.upsert(
        "P3",
        city="重庆",
        name="UNESCO 无评分",
        category="attraction",
        location=(106.6, 29.6),
    )
    store.upsert("P4", city="重庆", name="餐厅", category="food")
    store.upsert("P5", city="北京", name="别城", category="attraction")
    # tags 不在 upsert 签名内（导入作业走 ORM）——内存态直塞测加成
    store._memory["P3"]["tags"] = ["unesco"]
    hits = store.top_pois_in_city("重庆市", 10)
    names = [h["name"] for h in hits]
    assert "餐厅" not in names and "别城" not in names
    assert names.index("评分高点评多") < names.index("评分同但点评少")
    assert "UNESCO 无评分" in names  # 无评分不埋没
    # 2026-10-25 用户拍板 unesco>5A>4A>3A：tier 居首压过裸评分，
    # tier 内部再按 quality 排（P1 先于 P2）
    assert names[0] == "UNESCO 无评分"
    top = hits[1]
    assert top["best_visit_time"] == "any"
    assert top["location"] == (106.5, 29.5)


def test_top_pois_in_city_excludes_hotel_rows():
    """主池住宿出池（2026-11-07 实测：成都窗口混入 2 家 intl 标签酒店）。
    餐饮出池语义不变；中文类别（酒店/民宿）同拦。"""
    store = PoiDetailStore()
    store.upsert(
        "H1",
        city="成都",
        name="易宁阁宽窄别院(成都宽窄巷子地铁站店)",
        category="hotel",
        location=(104.05, 30.66),
        rating=4.7,
    )
    store.upsert(
        "H2",
        city="成都",
        name="梵隐·花间庭院villa朴墅",
        category="酒店",
        location=(104.06, 30.65),
        rating=4.8,
    )
    store.upsert(
        "S1",
        city="成都",
        name="春熙路",
        category="attraction",
        location=(104.08, 30.66),
        rating=4.7,
    )
    names = [h["name"] for h in store.top_pois_in_city("成都", 10)]
    assert names == ["春熙路"]


def test_top_pois_in_city_rec_tag_food_rows_stay_in_pool():
    """荐点餐厅入池豁免（2026-11-07 用户指令「WE CAN CHOOSE RESTRANT IN
    SITE IN CASE THEY ARE HV TAG LIKE KLOOK TRIPADVISOR ETC」）：带国际
    荐点标（klook/ta/curated 等）的餐饮行保留主池（选点提示词「用餐锚点」
    口径接通）；无标餐饮照旧出池；荐点标酒店不享豁免照旧出池。"""
    store = PoiDetailStore()
    store.upsert(
        "F1",
        city="成都",
        name="失重餐厅(环球中心店)",
        category="food",
        location=(104.061, 30.574),
        rating=4.5,
    )
    store._memory["F1"]["tags"] = ["curated", "intl"]
    store.upsert(
        "F2",
        city="成都",
        name="teamLab联名咖啡",
        category="food",
        location=(104.07, 30.58),
        rating=4.6,
    )
    store._memory["F2"]["tags"] = ["klook"]
    store.upsert(
        "F3",
        city="成都",
        name="无名苍蝇馆子",
        category="food",
        location=(104.08, 30.59),
        rating=4.9,
    )
    store.upsert(
        "F4",
        city="成都",
        name="非荐点标餐厅",
        category="food",
        location=(104.081, 30.591),
        rating=4.9,
    )
    store._memory["F4"]["tags"] = ["国家一级博物馆"]
    store.upsert(
        "H1",
        city="成都",
        name="带荐点标酒店",
        category="hotel",
        location=(104.09, 30.60),
        rating=4.9,
    )
    store._memory["H1"]["tags"] = ["intl", "layla"]
    store.upsert(
        "S1",
        city="成都",
        name="环球中心",
        category="attraction",
        location=(104.062, 30.575),
        rating=4.6,
    )
    names = [h["name"] for h in store.top_pois_in_city("成都", 10)]
    assert "失重餐厅(环球中心店)" in names
    assert "teamLab联名咖啡" in names
    assert "无名苍蝇馆子" not in names
    assert "非荐点标餐厅" not in names
    assert "带荐点标酒店" not in names
    assert "环球中心" in names
    # 餐饮行 category 原样带出（选点层按 food 消费，不冒充 sight）
    hit = next(
        h for h in store.top_pois_in_city("成都", 10) if h["name"] == "teamLab联名咖啡"
    )
    assert hit["category"] == "food"


# --- search_keyword 读侧 tier 并列裁决 (2026-10-28 泛称愿望落地) --------------


def test_search_keyword_tier_breaks_category_tie():
    """search_keyword 与 top_pois_in_city 同一套 hit_tier：类别/坐标并列时
    unesco > 5A > 裸行（泛称愿望落实要同类最佳）。"""
    store = PoiDetailStore()
    store.upsert(
        "B1",
        city="成都",
        name="成都博物馆",
        category="博物馆",
        location=(104.06, 30.65),
    )
    store.upsert(
        "B2",
        city="成都",
        name="金沙遗址博物馆",
        category="博物馆",
        location=(104.07, 30.68),
        source="5a",
    )
    store.upsert(
        "B3",
        city="成都",
        name="四川博物院",
        category="博物馆",
        location=(104.08, 30.66),
        source="unesco",
    )
    hits = store.search_keyword("成都", ["博物馆"])
    assert [h["source_poi_id"] for h in hits][:2] == ["B3", "B2"]


def test_search_keyword_exact_name_beats_tier():
    """专名精确命中稳居首位——tier 只作并列裁决不越位。"""
    store = PoiDetailStore()
    store.upsert(
        "B1", city="成都", name="博物馆", category="博物馆", location=(104.06, 30.65)
    )
    store.upsert(
        "B2",
        city="成都",
        name="金沙遗址博物馆",
        category="博物馆",
        location=(104.07, 30.68),
        source="5a",
    )
    hits = store.search_keyword("成都", ["博物馆"])
    assert hits[0]["source_poi_id"] == "B1"


def test_search_keyword_heritage_overlap_gives_tier():
    """名单互含与 top_pois 同权：裸 amap 行名 ⊂ unesco 名单行名 → tier 0
    （2026-11-03 名录序小值优先，unesco 档；灵隐飞来峰 ⊂ 灵隐飞来峰
    景区），压过同类裸行。"""
    store = PoiDetailStore()
    store.upsert(
        "C1", city="杭州", name="灵隐寺", category="风景区", location=(120.10, 30.24)
    )
    store.upsert(
        "C2",
        city="杭州",
        name="灵隐飞来峰",
        category="风景区",
        location=(120.11, 30.25),
    )
    store.upsert(
        "H1", city="杭州", name="杭州西湖文化景观", source="unesco"
    )  # 名单行（互含基准）
    store._memory["H1"]["name"] = "灵隐飞来峰景区"  # 名单行名改写模拟库内别名
    hits = store.search_keyword("杭州", ["灵隐"])
    ids = [h["source_poi_id"] for h in hits]
    assert ids.index("C2") < ids.index("C1")  # 互含 tier 0 压过裸行


# --- search_keyword 功能标签检索（2026-10-29 批打接线） -----------------------


def test_search_keyword_label_token_hits_tagged_row():
    """愿望词「演出」按 tags=['show'] 命中——《驼铃传奇》秀 名称无
    「演出」二字，靠功能标签吃到（label_pois 批打后读侧接线）。"""
    store = PoiDetailStore()
    store.upsert(
        "S1",
        city="西安",
        name="《驼铃传奇》秀",
        category="entertainment",
        location=(109.07, 34.37),
    )
    store._memory["S1"]["tags"] = ["show"]
    hits = store.search_keyword("西安", ["演出"])
    assert [h["source_poi_id"] for h in hits] == ["S1"]
    assert hits[0]["tags"] == ["show"]


def test_search_keyword_label_rank_beats_plain_hit():
    """标签命中排前：同类裸行（名含演出二字）让位给 tags=show 的正主——
    不对，同名层并列时精确名仍优先；此处验证标签命中优先于无标签同名。"""
    store = PoiDetailStore()
    store.upsert(
        "S1", city="成都", name="蜀风雅韵", category="娱乐", location=(104.05, 30.66)
    )
    store._memory["S1"]["tags"] = ["show"]
    store.upsert(
        "N1",
        city="成都",
        name="成都演出中心",
        category="娱乐",
        location=(104.06, 30.65),
    )
    hits = store.search_keyword("成都", ["演出"])
    ids = [h["source_poi_id"] for h in hits]
    assert ids.index("S1") < ids.index("N1")


def test_search_keyword_unesco_label_matches_prefix_family():
    """世界遗产愿望词（label "unesco"）须吃到 unesco_* 前缀族行（丝路
    点段 unesco_silk_road 等）——hit_tier 早已同档（2026-11-02 拍板），
    检索口径对齐；本测走内存路，DB 路为同口径的锚定前缀 LIKE。"""
    store = PoiDetailStore()
    store.upsert(
        "U1",
        city="西安",
        name="汉长安城未央宫遗址",
        category="风景区",
        location=(108.84, 34.29),
    )
    store._memory["U1"]["tags"] = ["unesco_silk_road"]
    hits = store.search_keyword("西安", ["世界遗产"])
    assert [h["source_poi_id"] for h in hits] == ["U1"]


def test_store_get_by_name_city_scoped():
    """2026-11-01 北京钟楼案：get_by_name 带 city 只认同城行。



    「钟楼」多城重名（北京行 vs 西安 manual 行），旧版全库 .first() 把

    北京行过继给西安条目（poi_id/地址/英文简介整套易主）。

    """

    store = PoiDetailStore()

    store.upsert(
        "ct_beijing_165",
        city="北京",
        name="钟楼",
        category="sight",
        location=(116.4128, 39.9443),
    )

    store.upsert(
        "manual_xian_zhonglou",
        city="西安",
        name="西安钟楼",
        category="attraction",
        location=(108.9440, 34.3409),
    )

    # 同城无精确同名行：宁可 None，绝不拿北京行冒充

    assert store.get_by_name("西安", "钟楼") is None

    # 同城精确行照常命中（带「市」后缀也认），并出 city 供调用方复核

    got = store.get_by_name("西安市", "西安钟楼")

    assert got is not None and got["poi_id"] == "manual_xian_zhonglou"

    assert got["city"] == "西安"

    # city=None（fast_lane 语义）：全库精确名照常

    assert store.get_by_name(None, "钟楼")["poi_id"] == "ct_beijing_165"


def test_hit_tier_unesco_silk_road_component():
    """丝路廊道点段（unesco_silk_road）读侧同 unesco 档（2026-11-13 名录序
    国际站 > unesco > 5A；原 11-02 大雁塔事故修复：点段代表行来源
    5a/relicpark 各异，只认 source 永远升不了档）。"""
    from app.services.poi_details import hit_tier

    assert hit_tier({"source": "relicpark", "tags": ["unesco_silk_road"]}, []) == 1
    assert hit_tier({"source": "5a", "tags": ["unesco_ming_tombs"]}, []) == 1
    assert hit_tier({"source": "5a", "tags": ["5a", "unesco_silk_road"]}, []) == 1
    # 5a source 明站压 intl 伞标签（catalog_rank 判定序）
    assert hit_tier({"source": "5a", "tags": ["intl"]}, []) == 2
    # 国际旅行网站档（ta/lp/viator/curated 明站）现为最高名录档 0
    assert hit_tier({"source": "baidu", "tags": ["lp"]}, []) == 0
    # 裸 intl 伞标按国际平台档计（共享模块既有约定：05/10 两路 import
    # 都写 intl 伞标，无站点明细时归平台档）
    assert hit_tier({"source": "baidu", "tags": ["intl"]}, []) == 3
    assert hit_tier({"source": "baidu", "tags": ["4a"]}, []) == 8


def test_name_overlap_rejects_midfix_subfacilities():
    """世遗互含收紧（11-03 拍板）：仅认头/尾相接——尾接通用类尾词放行
    （灵隐飞来峰↔灵隐飞来峰景区）、头接 ≤3 字地市前缀放行（北京颐和园）；
    中段嵌含不再认，挡「颐和园-船坞 / 冰雪嘉年华」类子设施借本体牌升档。"""
    from app.services.poi_details import _name_overlap

    assert _name_overlap("灵隐飞来峰", "灵隐飞来峰景区")
    assert _name_overlap("灵隐飞来峰景区", "灵隐飞来峰")
    assert _name_overlap("北京颐和园", "颐和园")
    assert _name_overlap("颐和园", "颐和园")
    assert not _name_overlap("颐和园-船坞", "颐和园")
    assert not _name_overlap("颐和园-冰雪嘉年华", "颐和园")
    assert not _name_overlap("颐和园文创商店", "颐和园")
    assert not _name_overlap("圆明园", "颐和园")
    assert not _name_overlap("秦始皇帝陵", "秦始皇兵马俑博物馆")


def test_match_text_names_core_matches_short_wish_but_not_city_prefix():
    """用户只写地名内核（朱家角），底库行是全称（朱家角古镇）也要认；
    但内核只有城市名（上海老街 → 上海）或带括号分店标记的行不许泛化命中。"""
    store = PoiDetailStore()
    store.upsert(
        "p1", city="上海", name="朱家角古镇", source="4a", category="attraction"
    )
    store.upsert(
        "p2", city="上海", name="上海老街(人民路)", source="x", category="nature"
    )
    store.upsert("p3", city="上海", name="上海博物馆", source="m1", category="museum")

    hits = store.match_text_names("上海", "上海 2 天，想去朱家角、外滩、上海博物馆")
    names = [h["name"] for h in hits]

    assert "朱家角古镇" in names
    assert "上海博物馆" in names
    assert "上海老街(人民路)" not in names
    # 全称写法（既有的整串匹配通道）不受影响
    assert [h["name"] for h in store.match_text_names("上海", "想去朱家角古镇")] == [
        "朱家角古镇"
    ]


class _TextMatchQuery:
    """match_text_names 的 DB 桩：过滤条件不参与，回全量给定行。"""

    def __init__(self, rows):
        self._rows = rows

    def filter(self, *args, **kwargs):
        return self

    def all(self):
        return self._rows


class _TextMatchSession:
    def __init__(self, rows):
        self._rows = rows

    def query(self, *cols):
        return _TextMatchQuery(self._rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _store_with_rows(rows) -> PoiDetailStore:
    return PoiDetailStore(session_factory=lambda: _TextMatchSession(rows))


def test_match_text_names_english_core_matches_proper_noun():
    """英文专名也要认（2026-11-16 用户「WHY ZHUJIAJIAO IS NOT RECOGNIZED」）：
    底库英文名是全称 Zhujiajiao Ancient Town，用户在文字里只写 ZHUJIAJIAO
    ——整名匹配要求 Ancient/Town 也在文里，永远不中。削尾缀取内核后按整词
    命中；园林类名字（Shanghai Botanical Garden）不受影响，不会因为文里写了
    Shanghai 就把植物园拉进必去。"""
    rows = [
        (
            "朱家角古镇",
            "Zhujiajiao Ancient Town",
            ["朱家角古镇景区"],
            "attraction",
            "上海",
        ),
        ("外滩", "The Bund", None, "nature", "上海"),
        ("上海博物馆", "Shanghai Museum", None, "museum", "上海"),
        ("上海植物园", "Shanghai Botanical Garden", None, "nature", "上海"),
        ("上海老街(人民路)", "Shanghai Old Street", None, "nature", "上海"),
    ]
    store = _store_with_rows(rows)

    names = [
        h["name"]
        for h in store.match_text_names(
            "上海",
            "2DAYS' SHANGHAI TRIP INCLDING ZHUJIAJIAO , SHANGHAI MUSEUM, "
            "THE BUND AND OTHERS",
        )
    ]

    assert "朱家角古镇" in names
    assert "上海博物馆" in names
    assert "外滩" in names
    assert "上海植物园" not in names
    # 老街类名字不削（削完只剩城市词 Shanghai → 任何句子都会命中）
    assert "上海老街(人民路)" not in names


# --- 回归：下线行不得经内存 _memory 在 status 闸后复活 ----------------------
class _PidsQuery:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *a, **k):
        return self

    def all(self):
        return self._rows


class _PidsSession:
    def __init__(self, rows):
        self._rows = rows

    def query(self, *cols):
        return _PidsQuery(self._rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_nonactive_pids_force_refresh_bypasses_ttl_cache():
    """force_refresh=True 跳过 300s 缓存重查（朱家角大清邮局：刚置
    inactive 后旧 active 快照 + _memory 不能复活）。"""
    rows = {"box": []}
    store = PoiDetailStore(session_factory=lambda: _PidsSession(rows["box"]))
    rows["box"] = []  # 先热缓存：库里无下线行
    assert store._nonactive_pids() == set()
    rows["box"] = [("ct_上海_356",)]  # 用户随后置 inactive
    assert store._nonactive_pids() == set()  # TTL 缓存仍旧空
    assert store._nonactive_pids(force_refresh=True) == {"ct_上海_356"}


# --- 下线名集跨市口径（2026-12-07 大明宫遗址博物馆案）----------------------


class _NamesSession:
    """``nonactive_names`` DB 桩：第 1 次 query 回全库下线行，第 2 次回
    同城 active 行（city 给定时才会发生第二次查询）。"""

    def __init__(self, inactive, active):
        self._batches = [inactive, active]
        self._i = 0

    def query(self, *cols):
        batch = self._batches[self._i] if self._i < len(self._batches) else []
        self._i += 1
        return _PidsQuery(batch)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_nonactive_names_covers_province_city_and_keeps_active_twin():
    """下线行的 city 可能是省级/归属地（大明宫遗址博物馆记的是「陕西」），
    按「city == 请求城」收窄会漏掉它；新口径＝全库下线名 − 本城 active 孪生。"""
    inactive = [
        ("大明宫遗址博物馆", ["大明宫博物馆"]),
        ("大明宫旅游景区", None),
        ("外滩", None),
    ]
    active = [("外滩", None)]
    store = PoiDetailStore(session_factory=lambda: _NamesSession(inactive, active))
    names = store.nonactive_names("西安")
    assert "大明宫遗址博物馆" in names
    assert "大明宫博物馆" in names  # 别名同样覆盖
    assert "大明宫旅游景区" in names
    assert "外滩" not in names  # 本城 active 孪生胜过下线孪生

    # 无城归属（多城会话定不出城）：返回全库下线名集（不查 active）。
    store2 = PoiDetailStore(session_factory=lambda: _NamesSession(inactive, []))
    all_names = store2.nonactive_names("")
    assert "外滩" in all_names
    assert "大明宫遗址博物馆" in all_names
