"""POI display details (address + opening hours) store (v2.4.4).

用户拍板 2026-10-19: enrichment results live in the pois table; the daily
job (app.jobs.refresh_pois) runs the source chain — 携程 sight pages
first, then 高德 v5 detail / keyword search — and planning READS this
store instead of fetching live. When the database is unreachable (MVP dev
without the docker db) the store degrades to an in-process dict so
planning keeps working; the next job run against the DB repopulates it.
"""

from __future__ import annotations

import bisect
import contextvars
import copy
import logging
import re
import time
from contextvars import Token
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from uuid import uuid4

from geoalchemy2 import Geometry
from sqlalchemy import String, and_, cast, func, or_

from app.models import Poi, Restaurant, TripadvisorLocation
from app.services.coords import gcj02_to_wgs84, make_point
from app.services.poi_classify import duration_upgradable
from app.services.poi_names import (
    latin_typo_near,
    latin_typo_prefix,
    place_core,
    place_core_en,
)

# 层级档位共享模块（2026-11-03 名录序全站唯一定义点）：catalog_rank 判档；
# order_source_tags 在下方薄委托 source_tag_key（app/jobs 从本模块
# import 该名，签名不变）
from app.services.source_tier import (
    INTL_PLATFORM_TAGS,
    INTL_SITE_TAGS,
    catalog_rank,
    named_site_count,
    source_tag_key,
)

logger = logging.getLogger(__name__)

#: geography → geometry 强转(ST_X/ST_Y 只接 geometry;直接上
#: geography 会报 function st_x(geography) does not exist)。
#: R28(2026-11-23)档案行带 POI 本体坐标——attach_access 沿坐标
#: 给合名/并卡卡继承近邻成员合格档案时用。
_GEOM_POINT = Geometry("POINT", srid=4326)


def _token_span(positions: dict[str, list[int]], tokens: list[str]) -> int | None:
    """同时含全部 tokens 的最短连续词窗（词序无关，用于「Great Wall of
    China at Mutianyu」↔「Mutianyu Great Wall」这类词序不同的名字）。"""
    anchor = min(tokens, key=lambda t: len(positions[t]))
    best: int | None = None
    for start in positions[anchor]:
        endpoints = [start]
        for token in tokens:
            if token == anchor:
                continue
            idxs = positions[token]
            j = bisect.bisect_left(idxs, start)
            cands = []
            if j < len(idxs):
                cands.append(idxs[j])
            if j:
                cands.append(idxs[j - 1])
            endpoints.append(min(cands, key=lambda p: abs(p - start)))
        span = max(endpoints) - min(endpoints) + 1
        best = span if best is None else min(best, span)
    return best


# ST_AsText(点几何) → "POINT(lon lat)"（geography 同样 lon 在前）
_POINT_WKT_RE = re.compile(r"POINT\((\S+) (\S+)\)")

# 回源刷新目标窗口（2026-10-28 用户拍板：地址/营业时间一行一月）——
# hours_updated_at 距今超 30 天（或 NULL）才进 stale_pois；每日作业照跑，
# 只是每行最多一月被碰一次（命中/未命中盖戳同权），配额烧耗降一个量级
_STALE_AFTER = timedelta(days=30)
# After a failed DB call, skip DB attempts for this long (memory
# serves instead). Bounds the down-db cost to ONE connect_timeout
# stall per window instead of one per call (2026-10-20 latency fix).
_DB_DOWN_COOLDOWN_SECONDS = 300.0
# Empty memory has nothing to serve: a long latch would ship empty
# candidate lists for minutes (2026-10-25 placeholder incident — one
# connect failure while the dev WSL db slept poisoned planning for the
# 300s window). Empty store retries the DB quickly instead; cost is one
# connect_timeout per request while down.
_DB_DOWN_EMPTY_RETRY_SECONDS = 5.0

# 层级档号（2026-11-03 名录序拍板，共享模块 source_tier 全站唯一定义点）：
# 2026-11-13 用户拍板：0=国际旅行网站(TA/LP/Viator/curated) 1=unesco
# 2=5a 3=国际平台 4=短视频 5=小红书 6=街区 7=风景名胜 8=4a 9=3a
# 10=未分层——国际站升到 unesco/5A 之前（与回填 SOURCE_PRIORITY 对齐）。
# 小值优先；boost 逐档递减（未列=1.0）；6 街区/7 风景名胜不打层级牌
# （_TIER_TAG 缺档即不注入）。
_TIER_BOOST = {
    0: 1.8,
    1: 1.6,
    2: 1.5,
    3: 1.4,
    4: 1.3,
    5: 1.25,
    6: 1.2,
    7: 1.15,
    8: 1.1,
    9: 1.05,
}
_TIER_TAG = {
    0: "intl",
    1: "unesco",
    2: "5a",
    3: "intl",
    4: "intl",
    5: "intl",
    8: "4a",
    9: "3a",
}


# 功能标签愿望词 → tags 内核（2026-10-29 功能标签批打后的读侧接线）：
# 「看演出 / citywalk / 逛古镇」按玩法标签检索，不再只 LIKE 名称/类别——
# 《驼铃传奇》秀 名称无「演出」二字，靠 tags=['show'] 命中。
_LABEL_TOKENS: dict[str, str] = {
    "演出": "show",
    "看演出": "show",
    "show": "show",
    "citywalk": "citywalk",
    "city walk": "citywalk",
    "压马路": "citywalk",
    "古镇": "historical_town",
    "名镇": "historical_town",
    "历史名镇": "historical_town",
    "世界遗产": "unesco",
    "unesco": "unesco",
    "5a": "5a",
    "5a级": "5a",
}


def _token_label(token: str) -> str | None:
    return _LABEL_TOKENS.get((token or "").strip().lower())


def _norm_label_tag(t: object) -> str:
    return str(t).strip().lower()


def _hit_has_label(h: dict, label: str | None) -> bool:
    """命中行 tags 是否带某功能标签（愿望词→标签后的读侧判定）。"""
    if not label:
        return False
    return label in {_norm_label_tag(t) for t in (h.get("tags") or [])}


def order_source_tags(tags: list[str]) -> list[str]:
    """多来源打标序——委托共享模块 source_tier（2026-11-03 名录序取代
    2026-10-26「国外榜单放前」：unesco 族最先）。jobs 从本模块 import
    此名，签名 (tags: list[str]) -> list[str] 不变。"""
    return sorted(tags, key=source_tag_key)


@lru_cache(maxsize=64)
def _heritage_ref_index(
    heritage: tuple[tuple[str, int], ...],
) -> tuple[
    dict[str, tuple[tuple[int, str, int], ...]],
    dict[str, tuple[tuple[int, str, int], ...]],
]:
    """名录参考名按首字/末字分桶（R97b，纯加速，判定语义逐位不变）。

    `hit_tier` 原先逐行扫整张名录：一次规划 6 个城市池 × 每池 ~234 行 ×
    302 条名录 ≈ 42 万次 `_name_overlap`（实测 0.78 s/请求，全在 CPU）。
    `_name_overlap` 只认「全等 / 首接 / 尾接」，三者都要求首字相同或末字
    相同，故按首字、末字建桶即可把候选压到个位数；桶内按原始下标升序，
    取第一个命中 → 与逐条扫描返回的档号完全一致（名录序 = 下标序）。
    """
    by_first: dict[str, list[tuple[int, str, int]]] = {}
    by_last: dict[str, list[tuple[int, str, int]]] = {}
    for pos, (ref, tier) in enumerate(heritage):
        s = (ref or "").strip()
        if not s:
            continue
        entry = (pos, s, tier)
        by_first.setdefault(s[0], []).append(entry)
        by_last.setdefault(s[-1], []).append(entry)
    return (
        {k: tuple(v) for k, v in by_first.items()},
        {k: tuple(v) for k, v in by_last.items()},
    )


def hit_tier(h: dict, heritage: list[tuple[str, int]]) -> int:
    """单行层级判定（读侧通用，2026-10-28 从 top_pois_in_city 提出共用）：
    名录序 catalog_rank（2026-11-13 拍板：国际站 > unesco > 5A，取代
    2026-11-03 的 unesco > 5A > 国际站；unesco_* 前缀族视同全量世遗）
    → 3a 兜底档 → 全库名单互含 → 10=未分层。返回档号小值优先：
    0=国际旅行网站 1=unesco 2=5a 3=国际平台 4=短视频 5=小红书 6=街区
    7=风景名胜 8=4a 9=3a。"""
    r = catalog_rank(h.get("source"), h.get("tags"))
    if r is not None:
        return r
    tags = {str(t).strip().lower() for t in (h.get("tags") or [])}
    source = str(h.get("source") or "").strip().lower()
    if "3a" in tags or source == "3a":
        return 9
    name = str(h.get("name") or "").strip()
    if len(name) < 3 or not heritage:
        return 10  # `_name_overlap` 本身要求双侧 ≥3 字
    by_first, by_last = _heritage_ref_index(tuple(heritage))
    # 首字桶 ∪ 末字桶（同一 ref 两侧都在时集合去重）；再按下标升序复原
    # 「名录序第一个命中」的语义。
    for _pos, ref, tier in sorted(
        {*by_first.get(name[0], ()), *by_last.get(name[-1], ())}
    ):
        if _name_overlap(name, ref):
            return tier
    return 10


def apply_tier_tag(h: dict, heritage: list[tuple[str, int]]) -> int:
    """判定层级并把层级标签并入 tags（档 0/3-5 统一打 intl 牌；6 街区/
    7 风景名胜无牌不注入），返回层级。读侧（top_pois_in_city /
    search_keyword / api/pois）共用。

    2026-11-13 国际站升首档后补一道名录来源牌：混合行（如 source=unesco
    + ta/lp 双榜）赢档是国际站（档 0 打 intl），但 unesco/5A 本体牌不能
    因此丢——按来源/既有 tag 追加 provenance 牌（unesco 优先于 5a）。
    """
    tier = hit_tier(h, heritage)
    tags = {str(t).strip().lower() for t in (h.get("tags") or [])}
    src = str(h.get("source") or "").strip().lower()
    prov = None
    if src == "unesco" or any(t.startswith("unesco") for t in tags):
        prov = "unesco"
    elif src == "5a" or "5a" in tags:
        prov = "5a"
    # 同名去重：5A 行的层级牌与来源牌都叫 5a，逐项判 `t not in tags` 会让
    # 同一枚徽标挂两次（['5a', '5a']，站点卡渲染两遍）。
    to_add: list[str] = []
    for cand in (_TIER_TAG.get(tier), prov):
        if cand and cand not in tags and cand not in to_add:
            to_add.append(cand)
    if to_add:
        h["tags"] = order_source_tags([*(h.get("tags") or []), *to_add])
    return tier


_GENERIC_TAILS = (
    "景区",
    "风景区",
    "旅游区",
    "风景名胜区",
    "名胜区",
    "公园",
    "国家公园",
    "森林公园",
    "湿地公园",
    "地质公园",
    "遗址",
    "遗址公园",
    "博物馆",
    "博物院",
    "纪念馆",
    "陈列馆",
    "故居",
    "陵",
    "园区",
    "度假区",
    "旅游度假区",
    "古城",
    "古镇",
    "老街",
    "街区",
)


@lru_cache(maxsize=65536)
def _name_overlap(a: str | None, b: str | None) -> bool:
    """名单互含匹配,仅认头/尾相接:尾接多余段须为通用类尾词(灵隐飞来峰↔
    灵隐飞来峰景区),头接多余段须 ≤3 字地市前缀(北京颐和园);中段嵌含
    不再认——挡「颐和园-船坞」类子设施借本体世遗牌升档。

    2026-12-05：备选装配对 1.9M 次同名对里重复调用（同主点 × 同池行在
    档/类/时长多条判定路径上反复比），纯字符串函数加缓存——同名对只算
    一次。"""
    a, b = (a or "").strip(), (b or "").strip()
    if len(a) < 3 or len(b) < 3:
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if long_.startswith(short):
        extra = re.sub(r"[\s\-—·・]", "", long_[len(short) :])
        return not extra or extra in _GENERIC_TAILS
    if long_.endswith(short):
        extra = re.sub(r"[\s\-—·・]", "", long_[: -len(short)])
        return 0 < len(extra) <= 3
    return False


# 内存行 mimic ORM attrs（top_pois_in_city / candidate_by_name 的回退路共用）
_MEM_ROW_SLOTS = (
    "source_poi_id",
    "name_zh",
    "city",
    "category",
    "address",
    "opening_hours",
    "source",
    "rating",
    "rating_count",
    "rating_source",
    "tags",
    "best_visit_time",
    "suggested_duration_min",
    "indoor",
    "rain_ok",
    "review_tags",
    "intro",
    "name_en",
    "address_en",
    "intro_en",
    "opening_hours_en",
    "review_tags_en",
    "reservation_required",
    "reservation_advance_days",
    "booking_url",
)


#: 请求内只读备忘（R96，2026-12-13 规划延迟实测）：一次 sites/confirm 里
#: `_resolve_must_poi_ids` 被出站审计调 3–4 次，每次 236 个库会话（~2.4s）；
#: `top_pois_in_city` 一次请求查 6 遍（每次整城行 + 分档）。备忘让同一
#: HTTP 请求内同一键的 POI 读只落一次库：
#: - 由 TraceIdMiddleware 在请求入口播种；asyncio.to_thread 的上下文副本
#:   共享同一个 dict（引擎缝在 worker 线程里读）；
#: - 请求外（后台任务、脚本、测试）没有备忘，行为与之前逐次查库一致；
#: - store 的任何写入先清空备忘（同请求先写后读仍读到新值）；
#: - 显式 force_refresh 的状态闸不走备忘（下线复查必须读最新库）。
_REQUEST_MEMO: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "poi_request_read_memo", default=None
)
_MEMO_MISS = object()


def begin_request_read_memo() -> Token:
    """请求入口播种只读备忘；返回 token 供请求出口复位。"""
    return _REQUEST_MEMO.set({})


def end_request_read_memo(token: Token) -> None:
    _REQUEST_MEMO.reset(token)


def request_read_memo_active() -> bool:
    return _REQUEST_MEMO.get() is not None


def _memo_get(key: tuple) -> object:
    memo = _REQUEST_MEMO.get()
    if memo is None:
        return _MEMO_MISS
    return memo.get(key, _MEMO_MISS)


def _memo_put(key: tuple, value: object) -> None:
    memo = _REQUEST_MEMO.get()
    if memo is not None:
        memo[key] = copy.deepcopy(value)


def _memo_clear() -> None:
    memo = _REQUEST_MEMO.get()
    if memo is not None:
        memo.clear()


#: 名录行（unesco/5A）名单的进程内 TTL 缓存。`candidate_by_name` 每次调用
#: 都重查整张名单（只读时并档用），实测 123 次/请求；名单只在回填作业里
#: 变，60s 内的陈旧只影响同名多行的择优档号。store 写入时一并失效。
_HERITAGE_CACHE_SECONDS = 60.0


class _MemRow:
    """Memory fallback row with the same attribute surface as the ORM Poi."""

    __slots__ = _MEM_ROW_SLOTS


def _candidate_from_row(row, loc_txt: str | None) -> dict:
    """ORM Poi 行 → 引擎候选 dict（top_pois_in_city / candidate_by_name
    共用，2026-11-01 从 top_pois_in_city 内的 build 提出）。"""
    m = _POINT_WKT_RE.match(loc_txt or "")
    # rating 可能是 Decimal/str/float（DB 列 vs amap 原文），统一安全转
    try:
        rating = float(row.rating) if row.rating else None
    except (TypeError, ValueError):
        rating = None
    return {
        "source_poi_id": row.source_poi_id,
        "name": row.name_zh,
        # 双语 P1：_en 并出（空时前端回退中文）
        "name_en": row.name_en,
        "address_en": row.address_en,
        "intro_en": (row.intro_en or "")[:60] or None,
        "opening_hours_en": row.opening_hours_en,
        "review_tags_en": row.review_tags_en or [],
        "city": row.city,
        "category": row.category,
        "address": row.address,
        "opening_hours": row.opening_hours,
        "source": row.source,
        "rating": rating,
        "rating_count": row.rating_count,
        # 评分跨源贴标尺（2026-11-07 拍板）：引擎 _quality 对 baidu 评分
        # ×0.9——rating_source 必须随候选投影下传（292 行有 baidu 评分，
        # 多为 baidu enrich 回填到非 baidu 行，不能按 source 推断）。
        "rating_source": row.rating_source,
        "tags": row.tags or [],
        "best_visit_time": row.best_visit_time or "any",
        "suggested_duration_min": row.suggested_duration_min,
        "indoor": row.indoor,
        "rain_ok": row.rain_ok,
        "review_tags": row.review_tags or [],
        "intro": (row.intro or "")[:60] or None,
        "reservation_required": row.reservation_required,
        "reservation_advance_days": row.reservation_advance_days,
        "booking_url": row.booking_url,
        "location": ((float(m.group(1)), float(m.group(2))) if m else None),
    }


def _memory_candidate_row(pid: str, v: dict, loc_txt: str | None) -> dict:
    """内存条目 → 引擎候选 dict（属性面与 ORM 行对齐后走同一构造器）。"""
    r = _MemRow()
    for slot in _MEM_ROW_SLOTS:
        setattr(r, slot, None)
    r.source_poi_id = pid
    r.name_zh = v.get("name")
    r.city = v.get("city")
    r.category = v.get("category")
    r.address = v.get("address")
    r.opening_hours = v.get("opening_hours")
    r.source = v.get("source") or "amap"
    r.rating = v.get("rating")
    r.rating_count = v.get("rating_count")
    r.tags = v.get("tags")
    r.best_visit_time = v.get("best_visit_time")
    r.suggested_duration_min = v.get("suggested_duration_min")
    r.indoor = v.get("indoor")
    r.rain_ok = v.get("rain_ok")
    r.review_tags = v.get("review_tags")
    r.intro = v.get("intro")
    r.name_en = v.get("name_en")
    r.address_en = v.get("address_en")
    r.intro_en = v.get("intro_en")
    r.opening_hours_en = v.get("opening_hours_en")
    r.review_tags_en = v.get("review_tags_en")
    r.reservation_required = v.get("reservation_required")
    r.reservation_advance_days = v.get("reservation_advance_days")
    r.booking_url = v.get("booking_url")
    return _candidate_from_row(r, loc_txt)


class PoiDetailStore:
    """Read/upsert POI display details; DB-backed with memory fallback."""

    def __init__(self, session_factory=None) -> None:
        self._factory = session_factory
        self._memory: dict[str, dict] = {}
        self._db_down_until = 0.0  # time.monotonic() deadline
        self._nonactive_pids_cache: set[str] | None = None
        self._nonactive_pids_at = 0.0
        self._heritage_cache: list[tuple[str, int]] | None = None
        self._heritage_at = 0.0

    def _db_available(self) -> bool:
        return self._factory is not None and (time.monotonic() >= self._db_down_until)

    def _note_db_failure(self) -> None:
        cooldown = (
            _DB_DOWN_COOLDOWN_SECONDS if self._memory else _DB_DOWN_EMPTY_RETRY_SECONDS
        )
        self._db_down_until = time.monotonic() + cooldown

    def db_degraded(self) -> bool:
        """DB 配置存在且刚失败、处于锁存窗口（规划占位出货门禁用）。

        factory=None（无 DB 部署的内存模式）不算降级——那是设计内形态。
        """
        return self._factory is not None and (time.monotonic() < self._db_down_until)

    def access_profiles(
        self, cities: list[str] | None = None
    ) -> dict[tuple[str, str], dict]:
        """库内到达方式档案（只取有班次接驳的行），键 (city, name)。

        规划装配用：``poi_access.attach_access`` 据此把接驳量挂到卡上。一次
        查询、进程内按城市集缓存（调用方缓存），失败静默空表（打车兜底）。
        """
        out: dict[tuple[str, str], dict] = {}
        if not self._db_available():
            return out
        try:
            with self._factory() as session:
                q = session.query(
                    Poi.city,
                    Poi.name_zh,
                    Poi.access_mode,
                    Poi.access_boarding,
                    Poi.access_boarding_lon,
                    Poi.access_boarding_lat,
                    Poi.access_service_minutes,
                    Poi.access_wait_minutes,
                    Poi.access_last_mile_minutes,
                    # R28:POI 本体坐标(geography → geometry 强转后取 XY)
                    func.ST_X(cast(Poi.location, _GEOM_POINT)).label("poi_lon"),
                    func.ST_Y(cast(Poi.location, _GEOM_POINT)).label("poi_lat"),
                ).filter(Poi.access_mode.isnot(None))
                if cities:
                    variants: list[str] = []
                    for city in cities:
                        bare = city[:-1] if city.endswith("市") else city
                        variants.extend([bare, bare + "市"])
                    if variants:
                        q = q.filter(Poi.city.in_(sorted(set(variants))))
                rows = q.all()
        except Exception:
            self._note_db_failure()
            logger.warning("poi_details: access profile read failed", exc_info=True)
            return out
        for row in rows:
            prof = {
                "access_mode": row[2],
                "access_boarding": row[3],
                "access_boarding_lon": float(row[4]) if row[4] is not None else None,
                "access_boarding_lat": float(row[5]) if row[5] is not None else None,
                "access_service_minutes": row[6],
                "access_wait_minutes": row[7],
                "access_last_mile_minutes": row[8],
                # R28:POI 本体坐标(NULL 防护同乘车点坐标口径)
                "poi_lon": float(row[9]) if row[9] is not None else None,
                "poi_lat": float(row[10]) if row[10] is not None else None,
            }
            name = (row[1] or "").strip()
            if not name:
                continue
            out[(str(row[0] or ""), name)] = prof
            out.setdefault(("", name), prof)
        return out

    # --- read ---------------------------------------------------------------

    def get(self, source_poi_id: str) -> dict | None:
        if self._db_available():
            try:
                with self._factory() as session:
                    row = (
                        session.query(Poi)
                        .filter_by(source="amap", source_poi_id=source_poi_id)
                        .one_or_none()
                    )
                    if row is None:
                        return None
                    return {
                        "poi_id": row.source_poi_id,
                        "address": row.address,
                        "opening_hours": row.opening_hours,
                        "hours_source": row.hours_source,
                        # 双语 P1 补链（2026-10-30）：_en 并出（空回退中文）
                        "name_en": row.name_en,
                        "address_en": row.address_en,
                        "intro_en": row.intro_en,
                        "opening_hours_en": row.opening_hours_en,
                        # 到达方式（2026-11-15，w12_0037）：城心口径摘要，
                        # 卡片「怎么去」与引擎粗判共用同一组列。
                        "access_mode": row.access_mode,
                        "access_minutes": row.access_minutes,
                        "access_gateway": row.access_gateway,
                        "access_gateway_minutes": row.access_gateway_minutes,
                        "access_note": row.access_note,
                        "access_note_en": row.access_note_en,
                        "access_source": row.access_source,
                        "hours_updated_at": (
                            row.hours_updated_at.isoformat()
                            if row.hours_updated_at
                            else None
                        ),
                    }
            except Exception:
                self._note_db_failure()
                logger.warning(
                    "poi_details: db read failed, memory fallback",
                    exc_info=True,
                )
        return self._memory.get(source_poi_id)

    def stale_pois(
        self,
        *,
        limit: int = 200,
        sources: tuple[str, ...] | None = None,
        city: str | None = None,
    ) -> list[tuple[str, str | None, str | None, str | None, str | None, str | None]]:
        """POIs whose hours are missing or older than 30 days (job targets;
        _STALE_AFTER 月度节奏 2026-10-28 定稿).

        返回 (source_poi_id, city, name_zh, source, location, hours_source)
        六元组；location 为 amap-ready "lon,lat"（GCJ-02，无坐标行
        None）——链③ text 配额尽(10021)时 client 降级 around-search 要用
        （2026-10-24）；hours_source 供 refresh 链行级护闸（'show' 行的
        opening_hours 是人工核好的场次时刻，不接受图商开放时间覆写，
        2026-11-07）。
        sources 非 None 时只返回指定 source 的行（骨架行按渠道分批回源
        用）。city 过滤必须在 SQL 层做——查询无 ORDER BY，limit 窗口是
        物理顺序前 N 行；若窗口外过滤，单城刷批次会拿不到行（2026-10-23
        实测：首 200 行全北京，其余城 total=0 饿死）。
        """
        cutoff = datetime.now(timezone.utc) - _STALE_AFTER
        city_names = (
            {city, f"{city}市", (city or "").removesuffix("市")} if city else None
        )
        if self._db_available():
            try:
                with self._factory() as session:
                    q = session.query(
                        Poi, func.ST_AsText(Poi.location).label("loc_txt")
                    ).filter(
                        Poi.hours_updated_at.is_(None) | (Poi.hours_updated_at < cutoff)
                    )
                    if sources is not None:
                        q = q.filter(Poi.source.in_(list(sources)))
                    if city_names:
                        q = q.filter(Poi.city.in_(city_names))
                    rows = q.limit(limit).all()
                    out = []
                    for r, loc_txt in rows:
                        m = _POINT_WKT_RE.match(loc_txt or "")
                        out.append(
                            (
                                r.source_poi_id,
                                r.city,
                                r.name_zh,
                                r.source,
                                f"{m.group(1)},{m.group(2)}" if m else None,
                                r.hours_source,
                            )
                        )
                    return out
            except Exception:
                self._note_db_failure()
                logger.warning(
                    "poi_details: db unreachable, memory fallback",
                    exc_info=True,
                )
        out: list[
            tuple[str, str | None, str | None, str | None, str | None, str | None]
        ] = []
        nonactive = self._nonactive_pids()
        for pid, v in self._memory.items():
            if pid in nonactive:
                continue
            ts = v.get("hours_updated_at")
            if ts is None or ts < cutoff:
                loc = v.get("location")
                out.append(
                    (
                        pid,
                        v.get("city"),
                        v.get("name"),
                        v.get("source") or "amap",
                        f"{loc[0]},{loc[1]}" if loc else None,
                        v.get("hours_source"),
                    )
                )
        if sources is not None:
            out = [t for t in out if (t[3] or "") in sources]
        if city_names:
            out = [t for t in out if t[1] in city_names]
        return out[:limit]

    def ping(self) -> bool:
        # Explicit probe: ignores the down-latch so the daily job and
        # a mid-session db start recover without a process restart.
        if self._factory is None:
            return False
        try:
            with self._factory() as session:
                session.query(Poi.id).first()
            self._db_down_until = 0.0
            return True
        except Exception:
            return False

    # --- write --------------------------------------------------------------

    def get_by_name(self, city: str | None, name: str) -> dict | None:
        """Exact-name lookup so appended rows serve later no-poi_id items.

        city 口径（2026-11-01 多城重名 POI 案，用户拍板「应选目标城行而不是
        异地同名行」）：带 city 时只认同城行——多城重名 POI，
        旧版全库 .first() 把异地行过继给本城条目（poi_id/地址/英文简介
        整套易主）。同城无行宁可 None（零配额自愈链会走图商补齐），
        绝不用异地行冒充；city=None（fast_lane 语义）维持全库命中。
        """
        name = (name or "").strip()
        if not name:
            return None
        city_names = None
        if city:
            c = city.strip()
            city_names = {c, f"{c}市", c.removesuffix("市")} - {""}
        if self._db_available():
            try:
                with self._factory() as session:
                    q = session.query(
                        Poi, func.ST_AsText(Poi.location).label("loc_txt")
                    ).filter(Poi.name_zh == name)
                    if city_names:
                        q = q.filter(Poi.city.in_(city_names))
                    # 去重轮收口（2026-11-01）：下线行不过继（与主池同口径）
                    q = q.filter((Poi.status.is_(None)) | (Poi.status == "active"))
                    pair = q.first()
                    if pair is None:
                        return None
                    row, loc_txt = pair
                    m = _POINT_WKT_RE.match(loc_txt or "")
                    return {
                        "poi_id": row.source_poi_id,
                        "city": row.city,
                        "address": row.address,
                        "opening_hours": row.opening_hours,
                        "hours_source": row.hours_source,
                        # 双语 P1 补链（2026-10-30）：_en 并出（空回退中文）
                        "name_en": row.name_en,
                        "address_en": row.address_en,
                        "intro_en": row.intro_en,
                        "opening_hours_en": row.opening_hours_en,
                        # 2026-10-30 补坐标（零配额治愈路径）：条目缺坐标时
                        # _backfill_locations 靠本跳直接拿库内坐标自愈，
                        # 不必烧图商配额（坐标 GCJ-02 (lon, lat) 或 None）。
                        "location": (
                            (float(m.group(1)), float(m.group(2))) if m else None
                        ),
                    }
            except Exception:
                self._note_db_failure()
                logger.warning("poi_details: db get_by_name failed", exc_info=True)
        nonactive = self._nonactive_pids()
        for key, v in self._memory.items():
            if key in nonactive:
                continue
            if v.get("name") != name:
                continue
            if city_names and (v.get("city") or "") not in city_names:
                continue  # 异地行不过继（与 DB 路同口径，2026-11-01）
            return dict(v, poi_id=key)
        return None

    def search_keyword(
        self, city: str | None, tokens: list[str], *, limit: int = 5
    ) -> list[dict]:
        """POI 底库关键字搜索（心愿落实先查库再打高德，用户拍板
        2026-10-24）。city 匹配同 stale_pois 三态；tokens 对 name_zh/
        category 做 LIKE，愿望词另按功能标签检索（2026-10-29：演出→show、
        citywalk、古镇→historical_town…打在 tags，名称无内核词的行如
        《驼铃传奇》秀 也能命中）。返回 amap 形状的骨架 dict（name/city/
        category/tags/source_poi_id/location/address/opening_hours/source/
        rating），按（名字精确命中，标签命中，有坐标，类别命中，hit_tier:
        名录序小值优先 unesco>5A>国际网站>国际平台>…>4A>3A>名单互含）
        降序——tier 只作同档并列裁决（2026-10-28 泛称愿望落地要同类最佳，
        与 top_pois_in_city 同一套层级判定；专名精确命中仍稳居首位不受
        影响）。"""

        toks = [t for t in (tokens or []) if t]
        if not toks:
            return []
        city_names = None
        if city:
            c = city.strip()
            city_names = {c, f"{c}市", c.removesuffix("市")} - {""}

        def rank(h: dict, heritage: list[tuple[str, int]]) -> tuple:
            n = (h.get("name") or "").strip()
            labels = [_token_label(t) for t in toks]
            return (
                any(n == t for t in toks),
                any(_hit_has_label(h, lb) for lb in labels),
                h.get("location") is not None,
                any(t in (h.get("category") or "") for t in toks),
                # 名录序档号小值优先（2026-11-03）：取负并入降序键
                -hit_tier(h, heritage),
            )

        if self._db_available():
            try:
                with self._factory() as session:
                    q = session.query(
                        Poi, func.ST_AsText(Poi.location).label("loc_txt")
                    )
                    if city_names:
                        q = q.filter(Poi.city.in_(city_names))
                    # 去重轮收口（2026-11-01）：愿望解析/H5 检索不见下线行
                    q = q.filter((Poi.status.is_(None)) | (Poi.status == "active"))
                    conds = []
                    for t in toks:
                        pat = f"%{t}%"
                        conds.append(Poi.name_zh.like(pat))
                        conds.append(Poi.category.like(pat))
                        label = _token_label(t)
                        if label:
                            # JSONB tags 文本化匹配功能标签（"show" 子串唯一，
                            # 词表无前缀碰撞）；tags 为 NULL 的行不命中该条件
                            conds.append(cast(Poi.tags, String).like(f'%"{label}"%'))
                            if label == "unesco":
                                # unesco_* 前缀族（丝路 unesco_silk_road/喀斯特
                                # unesco_karst…）与 hit_tier 同属世界遗产族
                                # （2026-11-02 拍板），精确串吃不到前缀行——
                                # 加起始引号锚定的前缀 LIKE：JSONB 文本化每个
                                # tag 形如 "unesco_silk_road"，%"unesco 只命中
                                # tag 开头（也涵盖 "unesco" 本尊），不出泛子串。
                                conds.append(cast(Poi.tags, String).like('%"unesco%'))
                    # 取 10× 再 Python 排序：LIMIT 内没有 tier 概念，取太少
                    # 会把同类的 unesco/5A 行截在排序之前（内存回退全库扫，
                    # 两路池深对齐）。
                    rows = q.filter(or_(*conds)).limit(limit * 10).all()
                    hits = []
                    for row, loc_txt in rows:
                        m = _POINT_WKT_RE.match(loc_txt or "")
                        hits.append(
                            {
                                "source_poi_id": row.source_poi_id,
                                "name": row.name_zh,
                                "city": row.city,
                                "category": row.category,
                                "tags": row.tags or [],
                                "address": row.address,
                                "opening_hours": row.opening_hours,
                                "source": row.source,
                                "rating": float(row.rating) if row.rating else None,
                                "location": (
                                    (float(m.group(1)), float(m.group(2)))
                                    if m
                                    else None
                                ),
                            }
                        )
                    heritage = self._heritage_names() if hits else []
                    hits.sort(key=lambda h: rank(h, heritage), reverse=True)
                    return hits[:limit]
            except Exception:
                self._note_db_failure()
                logger.warning(
                    "poi_details: db keyword search failed, memory fallback",
                    exc_info=True,
                )
        hits = []
        tok_labels = [(t, _token_label(t)) for t in toks]
        nonactive = self._nonactive_pids()
        for pid, v in self._memory.items():
            if pid in nonactive:
                continue
            if city_names and v.get("city") not in city_names:
                continue
            name = v.get("name") or ""
            hay = f"{name} {v.get('category') or ''}"
            vtags = {_norm_label_tag(t) for t in (v.get("tags") or [])}
            # 标签内核命中（DB 路 cast LIKE 的内存对应）：愿望词→玩法标签；
            # unesco 再吃前缀族（unesco_silk_road 等），对齐 DB 路锚定前缀
            # LIKE 与 hit_tier 的世界遗产族口径（2026-11-02 拍板）。
            if not any(
                t in hay
                or (
                    lb is not None
                    and (
                        lb in vtags
                        or (
                            lb == "unesco"
                            and any(vt.startswith("unesco") for vt in vtags)
                        )
                    )
                )
                for t, lb in tok_labels
            ):
                continue
            loc = v.get("location")
            hits.append(
                {
                    "source_poi_id": pid,
                    "name": name,
                    "city": v.get("city"),
                    "category": v.get("category"),
                    "tags": list(v.get("tags") or []),
                    "address": v.get("address"),
                    "opening_hours": v.get("opening_hours"),
                    "source": v.get("source") or "amap",
                    "rating": None,
                    "location": tuple(loc) if loc else None,
                }
            )
        heritage = self._heritage_names() if hits else []
        hits.sort(key=lambda h: rank(h, heritage), reverse=True)
        return hits[:limit]

    def candidate_by_name(self, city: str | None, name: str) -> dict | None:
        """精确同名完整候选（见 _candidate_by_name_uncached）。

        R96：请求内只读备忘——同一请求里同 (city, name) 只查一次库；备忘
        里存深拷贝，命中也回深拷贝，调用方改返回值不会串到下一次。"""
        key = ("candidate_by_name", city, name)
        hit = _memo_get(key)
        if hit is not _MEMO_MISS:
            return copy.deepcopy(hit)
        row = self._candidate_by_name_uncached(city, name)
        _memo_put(key, row)
        return row

    def _candidate_by_name_uncached(self, city: str | None, name: str) -> dict | None:
        """精确同名完整候选（2026-11-01 行程卡「换景点」）：name_zh 精确
        相等取行（city 三态收窄），同名多源行按 有坐标>tier>口碑 择一；
        返回 top_pois_in_city 同形状（含时段/时长/露天/预约字段），无
        命中返回 None——调用方提示用户，不静默换点。"""
        n = (name or "").strip()
        if not n:
            return None
        c = (city or "").strip().removesuffix("市")
        city_names = ({c, f"{c}市"} - {""}) if c else None
        rows_out: list[dict] = []
        if self._db_available():
            try:
                with self._factory() as session:
                    q = session.query(
                        Poi, func.ST_AsText(Poi.location).label("loc_txt")
                    ).filter(Poi.name_zh == n)
                    if city_names:
                        q = q.filter(Poi.city.in_(city_names))
                    # 去重轮收口（2026-11-01）：换景点不见下线行
                    q = q.filter((Poi.status.is_(None)) | (Poi.status == "active"))
                    rows_out = [_candidate_from_row(r, t) for r, t in q.limit(50).all()]
            except Exception:
                self._note_db_failure()
                logger.warning(
                    "poi_details: candidate_by_name db failed, memory fallback",
                    exc_info=True,
                )
                rows_out = []
        if not rows_out:
            # force_refresh：不用 300s 缓存——status 闸已确认本名下线，
            # 内存 _memory 不能借旧 active 快照复活已下线行。
            # R96：下线集只用来过滤命中的内存行——先按名/城挑出命中行，有
            # 命中才查。生产 _memory 为空，此前每次库未命中都白查一遍全库
            # 下线集（31ms × 240 次/请求）。过滤语义与行序不变。
            mem_hits = [
                (pid, v)
                for pid, v in self._memory.items()
                if (v.get("name") or "").strip() == n
                and not (city_names and (v.get("city") or "").removesuffix("市") != c)
            ]
            if mem_hits:
                nonactive = self._nonactive_pids(force_refresh=True)
                for pid, v in mem_hits:
                    if pid in nonactive:
                        continue
                    loc = v.get("location")
                    rows_out.append(
                        _memory_candidate_row(
                            pid, v, f"POINT({loc[0]} {loc[1]})" if loc else None
                        )
                    )
        # R57 别名等值绑定（2026-11-29 用户「成都场大熊猫基地没排进」案）：
        # 简报读点/落地给的是口语短名（大熊猫基地），正名是全称（成都大熊
        # 猫繁育研究基地），图商检索一挂整条丢弃。别名与正名同权参与精确
        # 绑定（contains 先例 api/pois.py:417）；元素级等值才收，不做子串
        # ——「博物馆」这类通用词永不误吸。别名数据由入库侧维护（repair
        # 口径与 鸟巢(国家体育场) 同类）。
        if not rows_out and self._db_available():
            try:
                with self._factory() as session:
                    q = session.query(
                        Poi, func.ST_AsText(Poi.location).label("loc_txt")
                    ).filter(Poi.name_aliases.contains([n]))
                    if city_names:
                        q = q.filter(Poi.city.in_(city_names))
                    q = q.filter((Poi.status.is_(None)) | (Poi.status == "active"))
                    rows_out = [_candidate_from_row(r, t) for r, t in q.limit(50).all()]
            except Exception:
                self._note_db_failure()
                logger.warning(
                    "poi_details: candidate_by_name alias db failed",
                    exc_info=True,
                )
                rows_out = []
        if not rows_out:
            # R96：同上——别名命中的内存行先挑出来，有命中才查下线集。
            mem_hits = [
                (pid, v)
                for pid, v in self._memory.items()
                if n in (v.get("name_aliases") or [])
                and not (city_names and (v.get("city") or "").removesuffix("市") != c)
            ]
            if mem_hits:
                nonactive = self._nonactive_pids(force_refresh=True)
                for pid, v in mem_hits:
                    if pid in nonactive:
                        continue
                    loc = v.get("location")
                    rows_out.append(
                        _memory_candidate_row(
                            pid, v, f"POINT({loc[0]} {loc[1]})" if loc else None
                        )
                    )
        if not rows_out:
            return None
        heritage = self._heritage_names()

        def pick(h: dict) -> tuple:
            return (
                1 if h.get("location") else 0,
                # 名录序档号小值优先（2026-11-03）：取负供 max 择优
                -apply_tier_tag(h, heritage),
                h.get("rating") or 0.0,
            )

        best = max(rows_out, key=pick)
        return best

    def candidates_by_names(
        self, cities: list[str] | None, names: list[str] | None
    ) -> dict[str, dict]:
        """批量精确同名候选（2026-12-05 生成墙钟预算）。

        生成快照此前对每条必去逐城调 ``candidate_by_name``——40 条必去 ×
        每查一次 0.3-2s（无 name_zh 索引的整表扫 + 每条重算 heritage）
        实测 13-60s，是 /sites/confirm 首版生成 2 分钟的最大单段。这里
        一次 ``name_zh IN (...)`` 取回全部行，按与 ``candidate_by_name``
        相同的 pick 规则择优；别名（JSONB 元素）用一条 OR 查询兜底；
        DB 不可用回落到内存一遍扫描。返回 ``{请求名: 最佳候选行}``，
        未命中的名字不出现在表里（调用方照旧走文本匹配/骨架兜底）。
        """
        wanted: list[str] = []
        for raw in names or []:
            n = str(raw or "").strip()
            if n and n not in wanted:
                wanted.append(n)
        if not wanted:
            return {}
        city_names: list[str] = []
        for raw in cities or []:
            c = str(raw or "").strip()
            if not c:
                continue
            for v in (c, c.removesuffix("市"), f"{c.removesuffix('市')}市"):
                if v and v not in city_names:
                    city_names.append(v)

        by_name: dict[str, list[dict]] = {}

        def _collect(rows) -> None:
            for row, loc_txt in rows:
                cand = _candidate_from_row(row, loc_txt)
                key = str(cand.get("name") or row.name_zh or "").strip()
                if key:
                    by_name.setdefault(key, []).append(cand)

        if self._db_available():
            try:
                with self._factory() as session:
                    q = session.query(
                        Poi, func.ST_AsText(Poi.location).label("loc_txt")
                    ).filter(Poi.name_zh.in_(wanted))
                    if city_names:
                        q = q.filter(Poi.city.in_(city_names))
                    q = q.filter((Poi.status.is_(None)) | (Poi.status == "active"))
                    _collect(q.limit(max(50, len(wanted) * 8)).all())
                    missing = [n for n in wanted if n not in by_name]
                    if missing:
                        _alias = or_(*[Poi.name_aliases.contains([n]) for n in missing])
                        aq = session.query(
                            Poi, func.ST_AsText(Poi.location).label("loc_txt")
                        ).filter(_alias)
                        if city_names:
                            aq = aq.filter(Poi.city.in_(city_names))
                        aq = aq.filter(
                            (Poi.status.is_(None)) | (Poi.status == "active")
                        )
                        for row, loc_txt in aq.limit(max(50, len(missing) * 8)).all():
                            cand = _candidate_from_row(row, loc_txt)
                            aliases = row.name_aliases or []
                            for n in missing:
                                if n in aliases:
                                    by_name.setdefault(n, []).append(cand)
            except Exception:
                self._note_db_failure()
                logger.warning(
                    "poi_details: candidates_by_names db failed, memory fallback",
                    exc_info=True,
                )

        missing = [n for n in wanted if n not in by_name]
        if missing:
            nonactive = self._nonactive_pids(force_refresh=True)
            wanted_set = set(missing)
            for pid, v in self._memory.items():
                if pid in nonactive:
                    continue
                key = str(v.get("name") or "").strip()
                if key not in wanted_set:
                    continue
                vcity = str(v.get("city") or "").removesuffix("市")
                if (
                    cities
                    and vcity
                    and vcity not in {c.removesuffix("市") for c in cities}
                ):
                    continue
                loc = v.get("location")
                by_name.setdefault(key, []).append(
                    _memory_candidate_row(
                        pid, v, f"POINT({loc[0]} {loc[1]})" if loc else None
                    )
                )

        if not by_name:
            return {}
        heritage = self._heritage_names()

        def pick(h: dict) -> tuple:
            return (
                1 if h.get("location") else 0,
                -apply_tier_tag(h, heritage),
                h.get("rating") or 0.0,
            )

        return {name: max(rows, key=pick) for name, rows in by_name.items() if rows}

    # 自由输入点名（2026-11-14「规划引擎根本不读输入」）：英文名/别名按词
    # 边界整段短语匹配，单词型名字只认长度 ≥6 的专名（Mutianyu），防
    # beijing/hutong 这类通用词把整城点成必去；住宿行剔除——长段描述里
    # 「北京天坛东门亚朵酒店」这类行比景点名字更早命中。
    _TEXT_NAME_MIN_LATIN_TOKEN = 6
    _TEXT_STAY_MARKS = (
        "酒店",
        "宾馆",
        "民宿",
        "客栈",
        "公寓",
        "青旅",
        "hotel",
        "hostel",
        "guesthouse",
        "resort",
        "apartment",
    )
    _TEXT_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
    # 词窗上限（2026-11-14）：「Great Wall of China at Mutianyu」这类英文
    # 语序与库名（Mutianyu Great Wall）不同，按「同样的词在几词之内都出现」
    # 判命中，7 词够容一个介词短语，又不至于把段首段尾的词拼成假命中。
    _TEXT_MAX_SPAN = 7
    _TEXT_STOPWORDS = frozenset(
        ("the", "of", "and", "at", "in", "on", "a", "an", "de", "la", "le", "du")
    )

    @classmethod
    def _text_row_is_stay(cls, name_zh, name_en, category) -> bool:
        cat = (category or "").strip().lower()
        if any(mark in cat for mark in ("hotel", "lodging", "stay", "住宿")):
            return True
        hay = f"{name_zh or ''} {name_en or ''}".lower()
        return any(mark in hay for mark in cls._TEXT_STAY_MARKS)

    def display_names_en(self, names: list[str]) -> dict[str, str]:
        """批量站点名 → 库内英文名（2026-11-25「选英文时站点还是中文」）。

        确认卡 chips 与回复句子的 EN 显示面：name_zh 精确等值优先，别名
        （JSONB 数组元素等值）承接——「国家体育场」由 鸟巢(国家体育场) 行
        接住。只取 active 行（与 search_keyword 同口径）；DB 失败/内存路
        无档一律空表，调用方回落中文名。显示糖：不改动任何数据层键名。
        """
        wanted: list[str] = []
        seen: set[str] = set()
        for n in names or []:
            t = (n or "").strip()
            if t and t not in seen:
                seen.add(t)
                wanted.append(t)
        out: dict[str, str] = {}
        if not wanted:
            return out
        if self._db_available():
            try:
                with self._factory() as session:
                    rows = (
                        session.query(Poi.name_zh, Poi.name_en, Poi.name_aliases)
                        .filter(
                            (Poi.status.is_(None)) | (Poi.status == "active"),
                            Poi.name_zh.in_(wanted),
                        )
                        .all()
                    )
            except Exception:
                self._note_db_failure()
                logger.warning("poi_details: en-name read failed", exc_info=True)
                return out
            for zh, en, _al in rows:
                if zh and en and zh not in out:
                    out[zh] = en
            miss = [w for w in wanted if w not in out]
            # 别名承接：JSONB 数组 cast text 后元素形如 "别名"，锚定引号的
            # LIKE 即元素级等值；LIKE 通配符/引号入名的行跳过（站名不含）。
            esc = [m for m in miss if not any(c in m for c in ("%", "_", '"'))]
            if esc:
                try:
                    with self._factory() as session:
                        alias_rows = (
                            session.query(Poi.name_en, Poi.name_aliases)
                            .filter(
                                (Poi.status.is_(None)) | (Poi.status == "active"),
                                or_(
                                    *[
                                        cast(Poi.name_aliases, String).like(f'%"{m}"%')
                                        for m in esc
                                    ]
                                ),
                            )
                            .all()
                        )
                except Exception:
                    self._note_db_failure()
                    logger.warning(
                        "poi_details: en-name alias read failed", exc_info=True
                    )
                    alias_rows = []
                for en, al in alias_rows:
                    if not en:
                        continue
                    for a in al or []:
                        t = str(a or "").strip()
                        if t in seen and t not in out:
                            out[t] = en
            return out
        # 内存路（测试桩/DB 降级窗口）：_memory 行带 name_en/name_aliases
        # 才命中（upsert 常规链路不写这两键 → 空表回落中文，语义不变）。
        for v in self._memory.values():
            en = (v.get("name_en") or "").strip()
            if not en:
                continue
            nm = (v.get("name") or "").strip()
            if nm in seen and nm not in out:
                out[nm] = en
            for a in v.get("name_aliases") or []:
                t = str(a or "").strip()
                if t in seen and t not in out:
                    out[t] = en
        return out

    def match_text_names(
        self, city: str | None, text: str, *, limit: int = 8
    ) -> list[dict]:
        """自由输入里点名的真实地点（2026-11-14 起步页长描述案）。

        用户把一趟行程写成一段话（“… starting with Tiananmen Square and the
        Forbidden City … Temple of Heaven … Summer Palace”），此前整段只当
        偏好串，品类 token 一个不中，等于引擎没读。这里按 name_zh /
        name_en / 别名在文中取名：中文名/别名按整串出现；英文名/别名按词
        边界短语匹配（「Temple of Heaven」「Forbidden City」），单词型名字
        只认长度 ≥6 的专名（「Mutianyu」）。住宿行剔除。
        返回轻量行 [{name, city, category}]，按命中短语长度降序。
        """
        probe = (text or "").strip()
        if not probe:
            return []
        city_names = None
        if city:
            c = city.strip()
            city_names = {c, f"{c}市", c.removesuffix("市")} - {""}
        spaced = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", probe.lower())
        words = spaced.split()
        positions: dict[str, list[int]] = {}
        for idx, word in enumerate(words):
            positions.setdefault(word, []).append(idx)

        def latin_score(v: str) -> int | None:
            vtoks = re.sub(r"[^0-9a-z]+", " ", v.lower()).split()
            if not vtoks:
                return None
            content = [
                t for t in vtoks if t not in self._TEXT_STOPWORDS and len(t) >= 3
            ]
            if not content:
                return None
            if len(vtoks) == 1:
                token = vtoks[0]
                if len(token) < self._TEXT_NAME_MIN_LATIN_TOKEN:
                    return None
                return len(token) if token in positions else None
            if not all(t in positions for t in vtoks):
                return None
            span = _token_span(positions, vtoks)
            if span is None or span > self._TEXT_MAX_SPAN:
                return None
            # 命中字符数：更具体的名字（慕田峪长城 > 长城）得分更高
            return sum(len(t) for t in content)

        def latin_core_score(v: str) -> int | None:
            """英文专名内核命中（2026-11-16 用户「WHY ZHUJIAJIAO IS NOT
            RECOGNIZED」案）：底库英文名是全称（Zhujiajiao Ancient Town），
            用户只写专名（Zhujiajiao / ZHUJIAJIAO）——整名匹配要求所有词都
            在文里，永远不中。削掉聚落/景区类通用尾缀后只剩一个 ≥6 字符的
            专名，且该词整词出现在文里才算命中（不做子串，也不认城市词：
            「Shanghai Botanical Garden」内核仍是两词，不会因写了 Shanghai
            就把植物园拉进来）。"""
            core = place_core_en(v)
            if core == v:
                return None
            toks = core.split()
            if len(toks) != 1:
                return None
            token = toks[0].lower()
            if len(token) < self._TEXT_NAME_MIN_LATIN_TOKEN:
                return None
            if token in self._TEXT_STOPWORDS:
                return None
            return len(token) if token in positions else None

        def best_score(
            name_zh: str, name_en: str, aliases
        ) -> tuple[int, str | None] | None:
            variants = [name_zh, name_en]
            variants.extend(a for a in (aliases or []) if isinstance(a, str))
            best: int | None = None
            fuzzy_word: str | None = None
            for variant in variants:
                v = (variant or "").strip()
                if len(v) < 2:
                    continue
                if self._TEXT_CJK_RE.search(v):
                    if v in probe:
                        best = max(best or 0, len(v))
                    continue
                score = latin_score(v)
                if score is None:
                    score = latin_core_score(v)
                if score is not None:
                    best = max(best or 0, score)
            if best is None:
                # 2026-11-16（用户「insert zhujiajiao」案）：用户口头只写地名
                # 内核（「朱家角」），底库行是全称（「朱家角古镇」）——整串
                # 匹配永远不中，只有 LLM 通道能救，LLM 一挂这句话就被丢掉。
                # 内核命中给低分（内核长度），同场有全称命中时全称仍排前。
                # 收紧：内核 ≥3 字（「上海老街」的内核是「上海」，2 字会把全城
                # 都吸进来）、名字带括号分店标记不走（上海博物馆(东馆)）。
                raw = (name_zh or "").strip()
                core = place_core(raw)
                if (
                    core
                    and core != raw
                    and len(core) >= 3
                    and "(" not in raw
                    and "（" not in raw
                    and core in probe
                ):
                    best = len(core)
            if best is None:
                # 拉丁专名容错（2026-11-17 ZHUJIAZUI 案）：文本里 ≥6 字母的
                # 词与英文名内核（单 token，聚落尾缀已削）共享前缀 ≥6、整体
                # 距离 ≤4 → 低分命中（zhujiazui→Zhujiajiao）。完整匹配恒优
                # 先；前缀锚定保证 lujiazui（共享前缀 0）不会被吸进来。
                en = (name_en or "").strip()
                if en and not self._TEXT_CJK_RE.search(en):
                    core_toks = place_core_en(en).split()
                    if len(core_toks) == 1:
                        fuzzy_core = core_toks[0].lower()
                        if (
                            len(fuzzy_core) >= self._TEXT_NAME_MIN_LATIN_TOKEN
                            and fuzzy_core not in self._TEXT_STOPWORDS
                        ):
                            for t in positions:
                                shared = latin_typo_prefix(t, fuzzy_core)
                                if shared is not None:
                                    best = max(best or 0, shared)
                                    fuzzy_word = t
            if best is None:
                return None
            return best, fuzzy_word

        hits: dict[
            str, tuple[int, str, str | None, str | None, str | None, str | None]
        ] = {}
        # 前缀容错认过的词 →（词 → 前缀命中行所在城市集）；近距档
        # 只对这些词、且只在这些城市里找「另一个映射」（2026-11-17
        # 用户拍板「GIVE 模糊匹配结果 … PROPOSE FOR CONFIRMATION」）。
        prefix_ctx: dict[str, set[str]] = {}
        core_rows: list[tuple[str, str, str, str | None, str | None]] = []

        def _latin_core_of(name_en: str | None) -> str | None:
            en = (name_en or "").strip()
            if not en or self._TEXT_CJK_RE.search(en):
                return None
            toks = place_core_en(en).split()
            if len(toks) != 1:
                return None
            core = toks[0].lower()
            if (
                len(core) < self._TEXT_NAME_MIN_LATIN_TOKEN
                or core in self._TEXT_STOPWORDS
            ):
                return None
            return core

        # R13o④/⑦a：命中行的完整列（source_poi_id/预约购票）——轻量行
        # 带键，live 缝的别名兜底（match_text_names 路径）此前拿不到。
        hit_rows: dict[str, dict] = {}

        def consider(
            name_zh,
            name_en,
            aliases,
            category,
            row_city,
            extra=None,
        ) -> None:
            name = (name_zh or "").strip()
            if not name or self._text_row_is_stay(name_zh, name_en, category):
                return
            core = _latin_core_of(name_en)
            if core:
                core_rows.append(
                    (name, core, (row_city or "").strip(), category, name_en)
                )
            scored = best_score(name_zh, name_en, aliases)
            if scored is None:
                return
            score, fuzzy_word = scored
            if fuzzy_word:
                prefix_ctx.setdefault(fuzzy_word, set()).add(
                    (row_city or "").strip().removesuffix("市")
                )
            prev = hits.get(name)
            if prev is None or score > prev[0]:
                hits[name] = (score, name, name_en, row_city, category, fuzzy_word)
                hit_rows[name] = dict(extra or {})

        if self._db_available():
            try:
                with self._factory() as session:
                    q = session.query(
                        Poi.name_zh,
                        Poi.name_en,
                        Poi.name_aliases,
                        Poi.category,
                        Poi.city,
                        # R13o④/⑦a：带全列供命中行回填（source_poi_id/预约
                        # 购票）。
                        Poi.source_poi_id,
                        Poi.booking_url,
                        Poi.website,
                        Poi.reservation_required,
                        Poi.reservation_advance_days,
                    ).filter((Poi.status.is_(None)) | (Poi.status == "active"))
                    if city_names:
                        q = q.filter(Poi.city.in_(city_names))
                    for row in q.all():
                        _row = tuple(row or ())
                        if len(_row) < 10:
                            # 短行容错（测试假会话只镜像旧 5 列形状）：
                            # 右侧补 None 保命——不因解包炸整段退内存兜底。
                            _row = _row + (None,) * (10 - len(_row))
                        (
                            _n_zh,
                            _n_en,
                            _n_alias,
                            _n_cat,
                            _n_city,
                            _n_pid,
                            _n_book,
                            _n_web,
                            _n_req,
                            _n_adv,
                        ) = _row[:10]
                        consider(
                            _n_zh,
                            _n_en,
                            _n_alias,
                            _n_cat,
                            _n_city,
                            extra={
                                "source_poi_id": _n_pid,
                                "booking_url": _n_book,
                                "website": _n_web,
                                "reservation_required": _n_req,
                                "reservation_advance_days": _n_adv,
                            },
                        )
            except Exception:
                self._note_db_failure()
                logger.warning(
                    "poi_details: text name match failed, memory fallback",
                    exc_info=True,
                )
        nonactive = self._nonactive_pids()
        for pid, value in self._memory.items():
            if pid in nonactive:
                continue
            if city_names and (value.get("city") or "") not in city_names:
                continue
            consider(
                value.get("name"),
                value.get("name_en"),
                value.get("name_aliases") or value.get("aliases"),
                value.get("category"),
                value.get("city"),
                extra={
                    "source_poi_id": value.get("source_poi_id"),
                    "booking_url": value.get("booking_url"),
                    "website": value.get("website"),
                    "reservation_required": value.get("reservation_required"),
                    "reservation_advance_days": value.get("reservation_advance_days"),
                },
            )
        # 近距档（2026-11-17 ZHUJIAZUI 案用户拍板「GIVE 模糊匹配结果 …
        # PROPOSE FOR CONFIRMATION」）：前缀容错认过的词，其另一个近距映射
        # （zhujiazui → 陆家嘴，距离 2）不再静默选边或静默丢弃——低分一并
        # 列出，交给确认卡点选。只在前缀命中的同城里找：跨城近名（朱家峪村）
        # 是撞名不是用户所指。
        for word, cities_hit in prefix_ctx.items():
            for name, core, row_city, category, name_en in core_rows:
                if name in hits:
                    continue
                if (row_city or "").strip().removesuffix("市") not in cities_hit:
                    continue
                if latin_typo_near(word, core) is None:
                    continue
                hits[name] = (1, name, name_en, row_city, category, word)
        ranked = sorted(hits.values(), key=lambda h: (-h[0], h[1]))
        # 泛名让位（2026-11-14）：文里写了「at Mutianyu」时，慕田峪长城 与
        # 泛卡「长城」会同时命中——名字被另一个命中名包含的行丢掉，留下
        # 更具体的那个（用户点名的是那一段长城）。
        names = [h[1] for h in ranked]
        kept = [
            h
            for h in ranked
            if not any(h[1] != other and h[1] in other for other in names)
        ]
        out_rows = []
        for _score, name, name_en, row_city, category, fuzzy_word in kept[:limit]:
            extra = hit_rows.get(name) or {}
            out_rows.append(
                {
                    "name": name,
                    "name_en": name_en,
                    "city": row_city,
                    "category": category,
                    "fuzzy_word": fuzzy_word,
                    # R13o④/⑦a：轻量行带全列——live 缝别名兜底此前拿不到
                    # source_poi_id/预约购票列（长安十二时辰有名无 poi、
                    # 别名命中的必去全无预约提示的根）。
                    "source_poi_id": extra.get("source_poi_id"),
                    "booking_url": extra.get("booking_url"),
                    "website": extra.get("website"),
                    "reservation_required": extra.get("reservation_required"),
                    "reservation_advance_days": extra.get("reservation_advance_days"),
                }
            )
        return out_rows

    def name_city_spread(self, name: str) -> list[str]:
        """同名行分布在哪些城市（active）——城市推断的歧义闸（2026-11-17
        用户拍板「城市按点名景点反推，除非同名分布在多城」）：同名出现在
        多个城市时不拿它猜目的地。返回去「市」尾的城市名列表。"""
        n = (name or "").strip()
        if not n:
            return []
        cities: set[str] = set()

        def _norm(c: object) -> str:
            return str(c or "").strip().removesuffix("市")

        if self._db_available():
            try:
                with self._factory() as session:
                    q = (
                        session.query(Poi.city)
                        .filter(Poi.name_zh == n)
                        .filter((Poi.status.is_(None)) | (Poi.status == "active"))
                        .distinct()
                    )
                    for (c,) in q.all():
                        cities.add(_norm(c))
            except Exception:
                self._note_db_failure()
                logger.warning(
                    "poi_details: name city spread db failed, memory fallback",
                    exc_info=True,
                )
        if not cities:
            nonactive = self._nonactive_pids()
            for pid, v in self._memory.items():
                if pid in nonactive:
                    continue
                if (v.get("name") or "").strip() == n:
                    cities.add(_norm(v.get("city")))
        return sorted(c for c in cities if c)

    _FOOD_CATEGORY_MARKS = ("food", "餐饮", "美食", "餐厅")
    # 主池住宿出池（2026-11-07 实测：成都 top-30 窗口混入 2 家 intl/layla
    # 标签酒店——易宁阁/西金中心，top_pois_in_city 只排 food 不排 hotel）
    _STAY_CATEGORY_MARKS = ("hotel", "酒店", "宾馆", "民宿", "客栈")
    # 餐饮入池豁免标（2026-11-07 用户指令「WE CAN CHOOSE RESTRANT IN SITE
    # IN CASE THEY ARE HV TAG LIKE KLOOK TRIPADVISOR ETC」）：带国际荐点
    # 标（ta/lp/viator/curated + 16 平台含 klook/裸 intl 伞标）的餐饮行
    # 当知名餐厅入主池（选点提示词本有用餐锚点消费口径）；住宿无此豁免。
    _REC_TAGS: frozenset[str] = frozenset(INTL_SITE_TAGS | INTL_PLATFORM_TAGS)

    @classmethod
    def _row_is_food(cls, category: str | None) -> bool:
        c = (category or "").strip()
        return any(mark in c for mark in cls._FOOD_CATEGORY_MARKS)

    @classmethod
    def _row_has_rec_tag(cls, tags: list | tuple | set | None) -> bool:
        tagset = {str(t).strip().lower() for t in (tags or [])}
        return bool(tagset & cls._REC_TAGS)

    @classmethod
    def _row_is_nonvisit(cls, category: str | None, tags: list | None = None) -> bool:
        """住宿恒出池；餐饮出池但带国际荐点标（ta/lp/viator/curated/klook
        等）的知名餐厅豁免入池（2026-11-07 用户指令，top_pois_in_city
        专用，search_keyword/备选池不受影响）。"""
        c = (category or "").strip()
        if any(mark in c for mark in cls._STAY_CATEGORY_MARKS):
            return True
        return cls._row_is_food(c) and not cls._row_has_rec_tag(tags)

    def _heritage_names(self) -> list[tuple[str, int]]:
        """全库 unesco/5A 名单行 (name_zh, tier)——读时并档用，不限城。

        R96：60s TTL 进程内缓存（见 _HERITAGE_CACHE_SECONDS）——此前每次
        调用都重查整张名单。查询失败不缓存，照旧回落 _memory。"""
        now = time.monotonic()
        cached = self._heritage_cache
        if cached is not None and now - self._heritage_at < _HERITAGE_CACHE_SECONDS:
            return list(cached)
        out: list[tuple[str, int]] = []
        if self._db_available():
            try:
                with self._factory() as session:
                    rows = (
                        session.query(Poi.name_zh, Poi.source)
                        .filter(Poi.source.in_(["unesco", "5a"]))
                        .all()
                    )
                    # 档号随 2026-11-13 名录序：国际站=0、unesco=1、
                    # 5a=2（小值优先）——heritage 名单只收 unesco/5a。
                    self._heritage_cache = [
                        (name, 1 if src == "unesco" else 2) for name, src in rows
                    ]
                    self._heritage_at = now
                    return list(self._heritage_cache)
            except Exception:
                self._note_db_failure()
                logger.warning("poi_details: heritage list query failed", exc_info=True)
        for v in self._memory.values():
            src = v.get("source")
            if src in ("unesco", "5a"):
                out.append((v.get("name") or "", 1 if src == "unesco" else 2))
        return out

    def _nonactive_pids(self, *, force_refresh: bool = False) -> set[str]:
        """全库下线行 source_poi_id 集（300s TTL 缓存）——内存回退路的
        退役闸：_memory 行由 upsert 写入、不带 status，靠身份集对齐
        DB 路的 (status IS NULL OR 'active') 口径（2026-11-04 公园/遗址
        下线后，DB 抖动 300s 回退窗会把已下线行重新捞进候选/检索）。

        force_refresh=True 跳过 TTL 缓存直接重查——status 闸在已确认
        某名已下线后再做「是否有 active 同名」复查时必须用最新集合，
        否则缓存里旧 active 快照 + 内存 _memory 会把刚下线的点复活
        （朱家角大清邮局类：置 inactive 后仍进提案卡）。"""
        now = time.monotonic()
        if (
            not force_refresh
            and self._nonactive_pids_cache is not None
            and now - self._nonactive_pids_at < _DB_DOWN_COOLDOWN_SECONDS
        ):
            return self._nonactive_pids_cache
        if self._db_available():
            try:
                with self._factory() as session:
                    rows = (
                        session.query(Poi.source_poi_id)
                        .filter(Poi.status.isnot(None), Poi.status != "active")
                        .all()
                    )
                    self._nonactive_pids_cache = {r[0] for r in rows}
                    self._nonactive_pids_at = now
            except Exception:
                self._note_db_failure()
                logger.warning(
                    "poi_details: nonactive pid list query failed", exc_info=True
                )
        return self._nonactive_pids_cache or set()

    def nonactive_names(self, city: str | None) -> set[str]:
        """下线行名字集（含别名）——图商补量旁路的退役闸：库命中 <10 时
        live 捞回的同名行若在库已下线，不得重新进候选池（2026-11-04）。

        2026-12-07 跨市口径修正：下线行的 ``city`` 可能是省级/归属地
        （如 ``大明宫遗址博物馆`` 记的是 ``陕西`` 而非 ``西安``），按
        「city == 请求城」收窄会漏掉它，确认卡与规划都照常放行。现在
        以**全库下线名集**为底，city 给定时再减掉「该城有 active 同名/
        别名行」的名字（active 孪生胜过下线孪生，不误杀）；city 为空
        （多城会话定不出城）时直接返回全库下线名集。DB 不可达时返回
        空集（有日志，不拦）。"""
        names: set[str] = set()
        if not self._db_available():
            return names
        c = (city or "").strip().removesuffix("市")
        try:
            with self._factory() as session:
                rows = (
                    session.query(Poi.name_zh, Poi.name_aliases)
                    .filter(Poi.status.isnot(None), Poi.status != "active")
                    .all()
                )
                alive: set[str] = set()
                if c:
                    live_rows = (
                        session.query(Poi.name_zh, Poi.name_aliases)
                        .filter(
                            (Poi.status.is_(None)) | (Poi.status == "active"),
                            Poi.city.in_({c, f"{c}市"}),
                        )
                        .all()
                    )
                    for name, aliases in live_rows:
                        if name:
                            alive.add(str(name))
                        for a in aliases or []:
                            if a:
                                alive.add(str(a))
                for name, aliases in rows:
                    if name:
                        names.add(name)
                    for a in aliases or []:
                        if a:
                            names.add(str(a))
        except Exception:
            self._note_db_failure()
            logger.warning("poi_details: nonactive names query failed", exc_info=True)
            return set()
        if c:
            names -= alive
        return names

    def top_pois_in_city(
        self, city: str, limit: int = 30, *, exclude_food: bool = True
    ) -> list[dict]:
        """引擎候选主池（见 _top_pois_in_city_uncached）。

        R96：请求内只读备忘——同一请求同 (city, limit, exclude_food) 只
        查一次库、只分一次档（此前一次规划查 6 遍）；深拷贝进出。"""
        key = ("top_pois_in_city", city, limit, exclude_food)
        hit = _memo_get(key)
        if hit is not _MEMO_MISS:
            return copy.deepcopy(hit)
        rows = self._top_pois_in_city_uncached(city, limit, exclude_food=exclude_food)
        _memo_put(key, rows)
        return rows

    def _top_pois_in_city_uncached(
        self, city: str, limit: int = 30, *, exclude_food: bool = True
    ) -> list[dict]:
        """引擎候选主池（DESIGN 8.1.1，2026-10-24）：同城确定性排序取 top N。
        住宿出池（2026-11-07：住宿行此前一直占窗口席位）；餐饮出池但带
        国际荐点标（ta/lp/viator/curated/klook 等）的知名餐厅豁免入池
        （2026-11-07 用户指令——选点提示词「用餐锚点」消费口径接通）。

        score = rating × 标签加成（tags 含 unesco/5A 乘 1.5）；rating_count
        只作同分 tie-break（2026-11-13 用户拍板「纯评分优先」——迪士尼
        4.6×23450 条点评不再压过豫园 4.8×0 条）；有坐标优先；无评分行按
        （有标签、有坐标）垫底但保留——5A/UNESCO 骨架可能尚未回源评分，
        不能因冷启动被埋没。返回 search_keyword 同形状 + 富化字段
        （rating_count/tags/best_visit_time/suggested_duration_min/
        indoor/rain_ok/review_tags/intro 摘要 ≤60 字）；location 为
        (lon, lat) 元组。
        """
        c = (city or "").strip().removesuffix("市")
        city_names = ({c, f"{c}市"} - {""}) if c else set()
        if not city_names:
            return []

        def score(h: dict) -> tuple:
            # A 级优先（2026-10-25 用户拍板，2026-11-03 起名录序小值优先）：
            # tier 取负在前——无评分的 5A/unesco 名单行也要压过裸 4.8 的
            # 边缘点（城市阳台事件）。
            rating = h.get("rating") or 0.0
            try:
                count = int(h.get("rating_count") or 0)
            except (TypeError, ValueError):
                count = 0
            tier = h.get("_tier")
            if tier is None:
                tier = 10  # 未分层（防御：出库前必经 apply_tier_tag）
            boost = _TIER_BOOST.get(tier, 1.0)
            if tier == 10:
                tags = {str(t) for t in (h.get("tags") or [])}
                if tags & {"michelin", "black_pearl"}:
                    boost = 1.5
            # 2026-10-30 拍板（修「距下一站距离/步行不显示」第二刀）：有坐标
            # 行整体压过无坐标骨架行——top-N 截断发生在排序后，若骨架行靠
            # tier 挤进前 30，消费端坐标闸剔除后池子只剩 3-6 行，检索配额
            # 一死整城落占位（10-30 成都/上海/重庆实录 no_loc_skipped=24-27）。
            # 骨架行垫底保留，backfill 补齐坐标后自动回到前列。
            # 第三键=纯评分（2026-11-13 用户拍板）：rating_count 退为同分
            # tie-break（第四键），点评量不再压评分。
            # 第五键=名录宽度（2026-11-13 豫园案）：同档同评分并count并列时
            # 多站背书行先（旧稳定键是 DB 物理序，ta/lp/sygic/mindtrip 四站
            # 地标被单站零分行压到池尾）。不跨档、不改有评分行次序。
            # 注意 rows_out.sort(reverse=True)：本键取正值才是「多者先」。
            return (
                1 if h.get("location") else 0,
                -tier,
                round(float(rating) * boost, 3),
                count,
                named_site_count(h.get("source"), h.get("tags")),
            )

        rows_out: list[dict] = []
        if self._db_available():
            try:
                with self._factory() as session:
                    q = session.query(
                        Poi, func.ST_AsText(Poi.location).label("loc_txt")
                    ).filter(
                        Poi.city.in_(city_names),
                        (Poi.status.is_(None)) | (Poi.status == "active"),
                    )
                    if exclude_food:
                        q = q.filter(
                            Poi.category.is_(None)
                            | and_(
                                *[
                                    ~Poi.category.like(f"%{mark}%")
                                    for mark in (
                                        *self._FOOD_CATEGORY_MARKS,
                                        *self._STAY_CATEGORY_MARKS,
                                    )
                                ]
                            )
                        )
                    q = q.limit(2000)
                    rows_out = [_candidate_from_row(r, t) for r, t in q.all()]
                    if exclude_food:
                        # 荐点餐厅豁免（2026-11-07 用户指令）：带国际荐点标
                        # 的餐饮行单独捞回（主流 food 行已在上一查询被 SQL
                        # 排除，带 tags 的 food 行全库个位数，二次小查询
                        # 不构成池稀释；住宿不享豁免照旧排除）。
                        fq = session.query(
                            Poi, func.ST_AsText(Poi.location).label("loc_txt")
                        ).filter(
                            Poi.city.in_(city_names),
                            (Poi.status.is_(None)) | (Poi.status == "active"),
                            Poi.tags.isnot(None),
                            or_(
                                *[
                                    Poi.category.like(f"%{mark}%")
                                    for mark in self._FOOD_CATEGORY_MARKS
                                ]
                            ),
                        )
                        rows_out.extend(
                            _candidate_from_row(r, t)
                            for r, t in fq.all()
                            if self._row_has_rec_tag(r.tags)
                        )
            except Exception:
                self._note_db_failure()
                logger.warning(
                    "poi_details: top_pois_in_city db failed, memory fallback",
                    exc_info=True,
                )
                rows_out = []
        if not rows_out:
            nonactive = self._nonactive_pids()
            for pid, v in self._memory.items():
                if pid in nonactive:
                    continue
                if (v.get("city") or "").removesuffix("市") != c:
                    continue
                if exclude_food and self._row_is_nonvisit(
                    v.get("category"), v.get("tags")
                ):
                    continue
                loc = v.get("location")
                rows_out.append(
                    _memory_candidate_row(
                        pid, v, f"POINT({loc[0]} {loc[1]})" if loc else None
                    )
                )
        heritage = self._heritage_names()

        for h in rows_out:
            tier = apply_tier_tag(h, heritage)
            h["_tier"] = tier
        # 同分最终按名字定序（2026-11-13 豫园案）：DB 查询无 ORDER BY，
        # 稳定排序的并列键=连接返回的物理行序，跨连接会漂——同输入同输出
        # 被破坏（豫园时而在池内第 11、时而掉出选点）。先按名字升序预排，
        # 再按 score 稳定排序，并列组内永远同名序。
        rows_out.sort(key=lambda h: str(h.get("name") or ""))
        rows_out.sort(key=score, reverse=True)
        for h in rows_out:  # 私有排序键剥掉，档号正名保留（2026-11-17 补点
            # 「priority + rating」口径）：此前 bench 候选全拿 tier=None，
            # 补点排序的档位键失效，只剩标签桶在说话（沙滩嘉年华案）。
            h["tier"] = h.pop("_tier", None)
        return rows_out[:limit]

    def recommendation_food_in_city(self, city: str, limit: int = 10) -> list[dict]:
        """荐点餐厅（2026-11-07 用户指令「有标记推荐的没进槽位…FIX IT」）：
        库内带国际荐点标（ta/lp/viator/curated/klook 等，同主池豁免
        _REC_TAGS 判定）的餐饮行，供餐槽位与图商实时检索并池——live
        amap 关键词搜索覆盖不到我们点名的店（红鼎宴/失重餐厅类）。

        返回 top_pois_in_city 同形状 hit + `rec_tagged: True` 键；无坐标
        骨架行照回（餐槽位由 rank_by_detour 的 999 垫底带兜住，无动线
        时不挡点名店进槽）。排序=有坐标>口碑（荐点行全库个位数，无需
        名录档细化）。DB 故障回落内存库，与读侧其他口径同款。"""
        c = (city or "").strip().removesuffix("市")
        city_names = ({c, f"{c}市"} - {""}) if c else set()
        if not city_names:
            return []
        hits: list[dict] = []
        if self._db_available():
            try:
                with self._factory() as session:
                    q = session.query(
                        Poi, func.ST_AsText(Poi.location).label("loc_txt")
                    ).filter(
                        Poi.city.in_(city_names),
                        (Poi.status.is_(None)) | (Poi.status == "active"),
                        Poi.tags.isnot(None),
                        or_(
                            *[
                                Poi.category.like(f"%{mark}%")
                                for mark in self._FOOD_CATEGORY_MARKS
                            ]
                        ),
                    )
                    for row, loc_txt in q.limit(50).all():
                        if not self._row_has_rec_tag(row.tags):
                            continue
                        hit = _candidate_from_row(row, loc_txt)
                        hit["rec_tagged"] = True
                        hits.append(hit)
            except Exception:
                self._note_db_failure()
                logger.warning(
                    "poi_details: recommendation_food db failed, memory fallback",
                    exc_info=True,
                )
                hits = []
        if not hits:
            nonactive = self._nonactive_pids()
            for pid, v in self._memory.items():
                if pid in nonactive:
                    continue
                if (v.get("city") or "").removesuffix("市") != c:
                    continue
                if not self._row_is_food(v.get("category")):
                    continue
                if not self._row_has_rec_tag(v.get("tags")):
                    continue
                loc = v.get("location")
                loc_txt = f"POINT({loc[0]} {loc[1]})" if loc else None
                hit = _memory_candidate_row(pid, v, loc_txt)
                hit["rec_tagged"] = True
                hits.append(hit)
        hits.sort(
            key=lambda h: (h.get("location") is not None, h.get("rating") or 0),
            reverse=True,
        )
        return hits[:limit]

    def restaurant_rows_in_city(self, city: str) -> list[dict]:
        """R29：「评分 × 地理」选餐的独立餐厅库行（2026-11-24 用户令
        「WE HV RESTRANTS IN BOTH POIS AND RESTRANT TABLES」）。

        `restaurants` 表（北京 550 行，267 行有 TripAdvisor 评分，米其林 67
        + 黑珍珠 22）此前只被读营业时间/菜系，从不进候选——选餐只能看见
        pois 里带荐点标的 4 条北京行。本方法把同城餐厅行投影成
        top_pois_in_city 同形状（category="food"），下游
        candidate_from_poi_dict / live._row_to_candidate / meals 零改动。

        评分口径：主 rating 优先；缺则折 ta_rating（rating_source="ta"——
        引擎 _quality 只对 baidu 评分 ×0.9），评分人数同取 TA 镜像。
        location 用 GCJ-02 列（与 pois.location 同一坐标系，测距不串味）。
        无库/失败 → []（调用方保持旧池，零行为变化）。
        """
        c = (city or "").strip().removesuffix("市")
        if not c:
            return []
        city_names = {c, f"{c}市"} - {""}
        if not self._db_available():
            return []
        try:
            with self._factory() as session:
                # ta_location_id 是 varchar、TA 表 location_id 是 bigint ——
                # 显式 cast（审计 SQL 同口径 t.location_id::text = r.ta_location_id）
                # 2026-12-05 生成墙钟：此前是**相关标量子查询**——restaurants
                # 每行都重扫一次 TA 表（北京/上海各 4.7s，快照构建 9.4s）。
                # 改为一次 group-by 子查询 + left join，同结果、单次扫描。
                ta_sub = (
                    session.query(
                        cast(TripadvisorLocation.location_id, String).label("loc_id"),
                        func.max(TripadvisorLocation.rating_count).label("ta_count"),
                    )
                    .group_by(cast(TripadvisorLocation.location_id, String))
                    .subquery()
                )
                rows = (
                    session.query(
                        Restaurant,
                        func.ST_AsText(Restaurant.location).label("loc_txt"),
                        ta_sub.c.ta_count,
                    )
                    .outerjoin(
                        ta_sub,
                        ta_sub.c.loc_id == Restaurant.ta_location_id,
                    )
                    .filter(
                        Restaurant.city.in_(city_names),
                        (Restaurant.status.is_(None)) | (Restaurant.status == "active"),
                    )
                    .limit(2000)
                    .all()
                )
        except Exception:
            self._note_db_failure()
            logger.warning(
                "poi_details: restaurant rows query failed for %s",
                city,
                exc_info=True,
            )
            return []
        out: list[dict] = []
        for row, loc_txt, ta_count in rows:
            name = row.name_zh or row.name_en
            if not name:
                continue
            rating = row.rating
            rating_source = row.rating_source
            count = row.rating_count
            if rating is None and row.ta_rating is not None:
                rating = row.ta_rating
                rating_source = "ta"
                count = ta_count
            try:
                rating_f = float(rating) if rating is not None else None
            except (TypeError, ValueError):
                rating_f = None
            m = _POINT_WKT_RE.match(loc_txt or "")
            out.append(
                {
                    "source_poi_id": row.source_poi_id,
                    "name": name,
                    "name_en": row.name_en,
                    "city": row.city,
                    "category": "food",
                    "address": row.address,
                    "address_en": row.address_en,
                    "opening_hours": row.opening_hours,
                    "opening_hours_en": row.opening_hours_en,
                    "source": row.source,
                    "rating": rating_f,
                    "rating_count": count,
                    "rating_source": rating_source,
                    "tags": list(row.tags or []),
                    "cuisine": row.cuisine,
                    "cuisine_group": row.cuisine_group,
                    "intro": (row.intro or "")[:60] or None,
                    "best_visit_time": None,
                    # 一餐 1h 起底：引擎 C-09 绑定槽时 dur 取 MEAL_DURATIONS
                    # 域（午 60/45/30、晚 90/60/45），默认 90 会把午餐收窄。
                    "suggested_duration_min": 60,
                    "location": ((float(m.group(1)), float(m.group(2))) if m else None),
                }
            )
        return out

    def alternatives_pool(self, city: str) -> list[dict]:
        """同城全量候选池（备选功能 2026-11-05 专用，与 top_pois_in_city
        同一套 DB/内存双路）：不按热度截 top N——同级备选按档号过滤后
        池子本来就小，截断会把同档冷门行提前埋掉。返回 search_keyword
        同形状 hit + `_tier`（hit_tier 名录档号，0=国际站..10=未分层，
        私有键不剥——消费方 poi_alternatives 直接用）。含餐行（备选规则
        自己按主点类别筛）；DB 故障回落内存库，与 top_pois_in_city 同款。
        """
        c = (city or "").strip().removesuffix("市")
        city_names = ({c, f"{c}市"} - {""}) if c else set()
        if not city_names:
            return []
        rows_out: list[dict] = []
        if self._db_available():
            try:
                with self._factory() as session:
                    q = session.query(
                        Poi, func.ST_AsText(Poi.location).label("loc_txt")
                    ).filter(
                        Poi.city.in_(city_names),
                        (Poi.status.is_(None)) | (Poi.status == "active"),
                    )
                    q = q.limit(3000)
                    rows_out = [_candidate_from_row(r, t) for r, t in q.all()]
            except Exception:
                self._note_db_failure()
                logger.warning(
                    "poi_details: alternatives_pool db failed, memory fallback",
                    exc_info=True,
                )
                rows_out = []
        if not rows_out:
            nonactive = self._nonactive_pids()
            for pid, v in self._memory.items():
                if pid in nonactive:
                    continue
                if (v.get("city") or "").removesuffix("市") != c:
                    continue
                loc = v.get("location")
                rows_out.append(
                    _memory_candidate_row(
                        pid, v, f"POINT({loc[0]} {loc[1]})" if loc else None
                    )
                )
        heritage = self._heritage_names()
        for h in rows_out:
            h["_tier"] = apply_tier_tag(h, heritage)
        return rows_out

    def upsert(
        self,
        source_poi_id: str,
        *,
        city: str | None = None,
        name: str | None = None,
        address: str | None = None,
        opening_hours: str | None = None,
        hours_source: str | None = None,
        source: str = "amap",
        category: str | None = None,
        location: tuple[float, float] | None = None,
        rating: float | None = None,
        rating_source: str | None = None,
        rating_count: int | None = None,
        photos: list | None = None,
        photos_source: str | None = None,
        phone: str | None = None,
        website: str | None = None,
        district: str | None = None,
        business_area: str | None = None,
        suggested_duration_min: int | None = None,
        duration_source: str | None = None,
        review_tags: list | None = None,
        review_tags_source: str | None = None,
        ticket_price_min: int | None = None,
        ticket_price_max: int | None = None,
        ticket_source: str | None = None,
    ) -> bool:
        """Persist display details; memory always written, DB best-effort.

        category/location 是 v2.5 骨架字段（外部源仅写名称/坐标/类别，
        用户拍板 2026-10-24：关键字搜到的店 APPEND 进 pois，沿用现有
        food/attraction 归类）；location 为 GCJ-02 (lon, lat)，入库按
        v1.7 铁律成对写 wgs84 副本。

        0009 富化字段写入语义（A/B 组，DESIGN §3.1/3.2）：rating/
        rating_count 随回源**刷新**（时间敏感值，高德/携程是真相）；
        photos/phone/website/district/business_area/suggested_duration/
        review_tags/ticket_price 只填空（已有值不覆盖——wikimedia 照片、
        ctrip 时长优先于 amap 兜底值）。
        """
        # R96：写入前清请求内只读备忘与名录缓存——同一请求先写后读读到新值。
        _memo_clear()
        self._heritage_cache = None
        # 列宽 varchar(500)（高德多季节营业时间串可超长，2026-10-23 实测
        # 114/200 行因 StringDataRightTruncation 丢写），入库前截断
        address = address[:500] if address else address
        opening_hours = opening_hours[:500] if opening_hours else opening_hours
        now = datetime.now(timezone.utc)
        mem = self._memory.setdefault(source_poi_id, {})
        if city and not mem.get("city"):
            mem["city"] = city
        if name and not mem.get("name"):
            mem["name"] = name
        if source and not mem.get("source"):
            mem["source"] = source
        if category and not mem.get("category"):
            mem["category"] = category
        if location and not mem.get("location"):
            mem["location"] = location
        if address:
            mem["address"] = address
        if opening_hours:
            mem["opening_hours"] = opening_hours
        if hours_source:
            mem["hours_source"] = hours_source
        if opening_hours:
            mem["hours_updated_at"] = now
        for key, value in (
            ("rating", rating),
            ("rating_source", rating_source),
            ("rating_count", rating_count),
            ("phone", phone),
            ("website", website),
            ("district", district),
            ("business_area", business_area),
            ("review_tags", review_tags),
            ("review_tags_source", review_tags_source),
            ("ticket_price_min", ticket_price_min),
            ("ticket_price_max", ticket_price_max),
            ("ticket_source", ticket_source),
        ):
            if value is None:
                continue
            if key in ("rating", "rating_source", "rating_count"):
                mem[key] = value  # 回源真相：随刷新
            elif not mem.get(key):
                mem[key] = value  # 富化：只填空
        # duration 特例（2026-10-25 拍板）：真值可升级 heuristic 地板，
        # 真值之间仍只填空；与下方 DB 写法保持同语义
        if suggested_duration_min is not None and (
            mem.get("suggested_duration_min") is None
            or mem.get("duration_source") == "heuristic"
        ):
            mem["suggested_duration_min"] = suggested_duration_min
            if duration_source:
                mem["duration_source"] = duration_source
        if photos and not mem.get("photos"):
            mem["photos"] = photos
            if photos_source:
                mem["photos_source"] = photos_source
        if self._factory is None or not self._db_available():
            return True
        point = make_point(*location) if location else None
        try:
            with self._factory() as session:
                row = (
                    session.query(Poi)
                    .filter_by(source=source, source_poi_id=source_poi_id)
                    .one_or_none()
                )
                if row is None:
                    row = Poi(
                        id=uuid4(),
                        source=source,
                        source_poi_id=source_poi_id,
                        city=city,
                        name_zh=name,
                        address=address,
                        opening_hours=opening_hours,
                        hours_source=hours_source,
                        hours_updated_at=now,
                    )
                    if category:
                        row.category = category
                    if point is not None:
                        row.location = point
                        row.wgs84_location = make_point(*gcj02_to_wgs84(*location))
                    session.add(row)
                else:
                    if city and not row.city:
                        row.city = city
                    if name and not row.name_zh:
                        row.name_zh = name
                    if category and not row.category:
                        row.category = category
                    if point is not None and row.location is None:
                        row.location = point
                        row.wgs84_location = make_point(*gcj02_to_wgs84(*location))
                    if address:
                        row.address = address
                    if opening_hours:
                        row.opening_hours = opening_hours
                    if hours_source:
                        row.hours_source = hours_source
                    if opening_hours:
                        row.hours_updated_at = now
                # 0009 富化字段（新旧行同规则：rating 系刷新，其余只填空）
                if rating is not None:
                    row.rating = rating
                if rating_source:
                    row.rating_source = rating_source
                if rating_count:
                    row.rating_count = rating_count
                if photos and row.photos is None:
                    row.photos = photos
                    if photos_source:
                        row.photos_source = photos_source
                for attr, value in (
                    ("phone", phone),
                    ("website", website),
                    ("district", district),
                    ("business_area", business_area),
                    ("review_tags", review_tags),
                    ("review_tags_source", review_tags_source),
                    ("ticket_price_min", ticket_price_min),
                    ("ticket_price_max", ticket_price_max),
                    ("ticket_source", ticket_source),
                ):
                    if value is None or getattr(row, attr) is not None:
                        continue
                    setattr(row, attr, value)
                # duration 特例（同内存层语义）：真值升级 heuristic 地板
                if suggested_duration_min is not None and duration_upgradable(row):
                    row.suggested_duration_min = suggested_duration_min
                    if duration_source:
                        row.duration_source = duration_source
                session.commit()
            return True
        except Exception:
            self._note_db_failure()
            logger.warning("poi_details: db upsert failed (memory kept)", exc_info=True)
            return True

    def touch_hours_checked(self, source_poi_id: str) -> bool:
        """MISS 冷却：只盖 hours_updated_at=now，不写 hours/source。

        永久缺 hours 的行（骨架不可匹配等）原本每轮重复查询、一天
        多次烧 text 配额（2026-10-24 实测 200 连续超限）；盖戳即出
        stale_pois 窗口（2026-10-28 起窗口 30 天，未命中同样静默一月）。
        内存同步盖；DB UPDATE 失败只记日志不抛（冷却失败无害，下轮
        多查一次而已）。
        """
        now = datetime.now(timezone.utc)
        _memo_clear()  # R96：营业时间变了，请求内备忘的候选行作废
        mem = self._memory.get(source_poi_id)
        if mem is not None:
            mem["hours_updated_at"] = now
        if self._factory is None or not self._db_available():
            return True
        try:
            with self._factory() as session:
                session.query(Poi).filter(Poi.source_poi_id == source_poi_id).update(
                    {Poi.hours_updated_at: now}
                )
                session.commit()
        except Exception:
            self._note_db_failure()
            logger.warning("poi_details: hours touch failed", exc_info=True)
        return True


_store_singleton: PoiDetailStore | None = None


def get_poi_detail_store() -> PoiDetailStore:
    """Process-wide lazy singleton; DB factory wired when available."""
    global _store_singleton
    if _store_singleton is None:
        from app.db import get_session_factory

        try:
            factory = get_session_factory()
        except Exception:
            logger.error(
                "poi_details: session factory unavailable, in-memory only",
                exc_info=True,
            )
            factory = None
        _store_singleton = PoiDetailStore(session_factory=factory)
    return _store_singleton
