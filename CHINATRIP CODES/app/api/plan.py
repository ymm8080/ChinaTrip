"""Plan-agent API (design v2.0 §6.1-§6.3): progressive multi-city planning.

POST /api/v1/plan/start          — <=2 clarifications or an immediate v0
POST /api/v1/plan/{id}/message   — conversational diff iterations
POST /api/v1/plan/{id}/sites/confirm — H5 点选必去确认直插心愿单
POST /api/v1/plan/{id}/save      — explicit save: upsert the working
                                   copy into the itinerary store and
                                   freeze a snapshot (2026-10-20:
                                   planning NEVER auto-persists)

X-Device-ID is required on all routes. Transient LLM failures degrade
in-conversation (one retry, then a friendly reply — the session and plan
survive); the v0 path degrades to a placeholder plan instead of failing
(§6.1 time-to-first-itinerary contract). 502 stays as the safety net for
anything the agent still raises.
"""

import asyncio
import base64
import logging
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
from time import monotonic
from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    UploadFile,
)
from pydantic import BaseModel, Field, field_validator

from app.api.amap import get_search_chain
from app.api.hotels import search_hotel_candidates
from app.api.itineraries import (
    _account_from_auth,
    _owned_record,
    get_entitlement_service,
    get_itinerary_service,
    get_store,
)
from app.api.translate import get_translation_service
from app.api.trip_items import get_trip_item_service
from app.config import Settings, get_settings
from app.db import get_session_factory
from app.services.agent.hotel_stays import (
    _hotel_placeholder,
    _morning_card_of,
    _night_card_of,
    _same_hotel,
    attach_hotel_mornings,
    attach_hotel_nights,
    hotel_morning_label,
    hotel_stay_bounds,
    is_hotel_morning,
    is_hotel_night,
    paired_hotel_card,
    reanchor_hotel_cards,
    reanchor_hotel_nights,
    sync_hotel_stay,
    sync_stay_cities,
)
from app.services.agent.plan import (
    _EN_DAY_MONTH_RE,
    _EN_MONTH_DAY_RE,
    _EN_MONTHS,
    _MIN_BRIEF_TEXT,
    _TEXT_MD_RE,
    _TEXT_YMD_RE,
    PlanningAgent,
    PlanSession,
    PlanSessionStore,
    PoiStoreUnavailableError,
    _brief_is_route_declaration,
    _city_day_has_content,
    _count_text_dates,
    _enforce_city_coherence,
    _extract_transport_numbers,
    _fallback_sequence_times,
    _find_transfer_item,
    _leg_date_iso,
    _normalize_city,
    _open_meal_leg_gaps,
    _parse_days,
    _parse_text_start_date,
    _resolve_brief_cities,
    _trip_brief,
    clarify_questions,
    dedupe_plan_visits,
    drop_dangling_visits,
    enforce_entry_gate,
    heal_arrival_light,
    heal_free_meal_cards,
    heal_item_ids,
    heal_leg_gaps,
    heal_meal_cards,
    heal_non_meal_meal_cards,
    validate_plan,
)
from app.services.agent.wish_fast import consume_fast_turn
from app.services.ctrip_hours import get_ctrip_hours
from app.services.entitlement import EntitlementService
from app.services.fast_lane import FastLane
from app.services.flights import build_flight_transfer_item
from app.services.flights_variflight import build_flight_service
from app.services.gate import Lane, RequestGate
from app.services.itinerary import DiffOp, GeoPoint, TransferItem, VisitItem, mutate
from app.services.itinerary.hotfix_1117 import (
    evict_fillers_when_must_unseated,
    evict_pre_remote_fillers,
    fold_restaurant_visit_cards,
    rescue_entry_gated_musts,
    reseat_stranded_remote_musts,
    restore_evicted_fillers,
    retime_remote_day_from_access,
)
from app.services.itinerary.legs import annotate_legs, attach_return_cards
from app.services.itinerary.models import (
    UnplacedCandidate,
    day_timeline_key,
    order_day_items,
)
from app.services.itinerary.pipeline import align_render_card_cities
from app.services.itinerary.request_coverage import (
    dedupe_unplaced_against_scheduled,
    demote_untimed_musts,
    ensure_must_disclosure,
    overcapacity_advice,
    unarranged_must_visits,
)
from app.services.itinerary_store import (
    ItineraryRecord,
    ItineraryService,
    QuotaExceededError,
)
from app.services.lane_metrics import get_lane_metrics
from app.services.lang_ctx import L, get_lang
from app.services.llm import get_flash_adapter, get_llm_adapter
from app.services.llm.base import ChatMessage
from app.services.llm.zhipu import LLMError
from app.services.map_provider import (
    build_client_chain,
    build_map_client,
    map_ready,
)
from app.services.offer_cards import flight_offer_cards, train_offer_cards
from app.services.poi_alternatives import attach_plan_alternatives
from app.services.poi_details import get_poi_detail_store
from app.services.state_persist import (
    PersistentPlanSessionStore,
    db_path_from_url,
    get_state_backend,
)
from app.services.task_queue import TaskStore, get_task_store
from app.services.trains import get_train_service
from app.services.translate import TranslationService
from app.services.trip_orchestrator.nlu import (
    _norm_site_name,
    _restart_named_musts,
    _restart_route_only,
)
from app.services.trip_orchestrator.rounds import _canonical_city
from app.services.weather import daily_weather_text
from app.services.web_reader import find_urls

router = APIRouter(prefix="/api/v1", tags=["plan"])
logger = logging.getLogger(__name__)


# R91（2026-12-04）读闸墙钟预算：冷缓存 10 天会话首开实测探针 120s/420s 超时
# ——24 对腿 × amap 单次超时 + 逐城 top200 补点池 + 班次表回填串成一条长链。
# 预算内能测多少测多少；超时即停发新的实测/库扫，腿保留直线估算并披露，
# 补点留到下次打开。GET 必须在有限时间内返回，绝不挂死。
GET_GATE_BUDGET_SECONDS = 25.0

_MAX_START_IMAGES = 4
_MAX_IMAGE_BYTES = 6 * 1024 * 1024
_ALLOWED_IMAGE_MIME = {
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/webp",
    "image/bmp",
}


# 区间第二端点裸日号（2026-11-23 审计补）：「12月10日到13号」「Dec 10 to
# 13」——第二端点省略月份/「日」字。裸号后跟「月」或数字的不匹配
# （「11月30号-12月7号」由完整日期族处理，防 \d{1,2} 回溯吃「1」）。
_CN_RANGE_BARE_RE = re.compile(
    r"(\d{1,2})月(\d{1,2})[日号]\s*[到至~～\-–—]{1,2}\s*"
    r"(\d{1,2})(?![\d月年])(?:[日号])?"
)
_EN_RANGE_BARE_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|"
    r"dec(?:ember)?)[.\s/]*(\d{1,2})(?:st|nd|rd|th)?\s*"
    r"(?:to|till|until|through|[~–—-])\s*"
    r"(\d{1,2})(?:st|nd|rd|th)?(?!\d)",
    re.IGNORECASE,
)


def _text_date_span_days(text: str) -> int | None:
    """文内起止日期区间 → 天数（2026-11-23 用户拍板「IF I INPUT ENOUGH
    INFORMATION, THERE SHOULD BE NO POP UP WINDOW」）。

    文里带 ≥2 个绝对日期（11月30号到12月7号 / 2026-11-30~12-07 /
    Nov 30 to Dec 7）时，行程天数=首末日期跨度——起止都给了就是完整信息，
    正则直推、不依赖 LLM（11-23 早实锤 LLM 周配额 429 全灭，trip_facts
    兜底失效，「11月30号到12月7号」类区间句被弹行前卡）。年份口径与
    _parse_text_start_date 一致：月日缺省年份=今年、已过进下一年，YMD
    绝对日期不滚动；相对词（今天/明天/下周X）不参与区间推断，仍走 LLM
    兜底。不同日期 <2 或跨度出 1..30 → None（走既有信息不足闸）。"""
    t = str(text or "")
    if not t:
        return None
    today = (datetime.now(timezone.utc) + timedelta(hours=8)).date()
    days: list[date] = []
    # 区间第二端点裸日号先扫、命中即掩（2026-11-23 审计）：
    # 首端点按既有滚年规则；末端裸号 <首日 → 次月（「11月30号到2号」）。
    for _rex in (_CN_RANGE_BARE_RE, _EN_RANGE_BARE_RE):
        _hit = False
        for _m in _rex.finditer(t):
            try:
                if _rex is _CN_RANGE_BARE_RE:
                    _mon = int(_m.group(1))
                    _d1, _d2 = int(_m.group(2)), int(_m.group(3))
                else:
                    _mon = _EN_MONTHS.get(_m.group(1).lower()[:3])
                    if _mon is None:
                        continue
                    _d1, _d2 = int(_m.group(2)), int(_m.group(3))
                _first = date(today.year, _mon, _d1)
                if _first < today:
                    _first = date(today.year + 1, _mon, _d1)
                _mon2 = _mon + 1 if _d2 < _d1 else _mon
                _yr2 = _first.year + 1 if _mon2 > 12 else _first.year
                if _mon2 > 12:
                    _mon2 -= 12
                days.append(_first)
                days.append(date(_yr2, _mon2, _d2))
                _hit = True
            except ValueError:
                continue
        if _hit:
            t = _rex.sub("□", t)
    # 逐族扫描、命中即掩：防「2026年11月30号」被 YMD+MD 各计一次。
    for m in _TEXT_YMD_RE.finditer(t):
        try:
            days.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            continue
    masked = _TEXT_YMD_RE.sub("□", t)
    for m in _TEXT_MD_RE.finditer(masked):
        try:
            cand = date(today.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            continue
        if cand < today:
            cand = date(today.year + 1, int(m.group(1)), int(m.group(2)))
        days.append(cand)
    masked = _TEXT_MD_RE.sub("□", masked)
    for m in _EN_MONTH_DAY_RE.finditer(masked):
        mon = _EN_MONTHS.get(m.group(1).lower()[:3])
        if mon is None:
            continue
        try:
            cand = date(today.year, mon, int(m.group(2)))
        except ValueError:
            continue
        if cand < today:
            cand = date(today.year + 1, mon, int(m.group(2)))
        days.append(cand)
    masked = _EN_MONTH_DAY_RE.sub("□", masked)
    for m in _EN_DAY_MONTH_RE.finditer(masked):
        mon = _EN_MONTHS.get(m.group(2).lower()[:3])
        if mon is None:
            continue
        try:
            cand = date(today.year, mon, int(m.group(1)))
        except ValueError:
            continue
        if cand < today:
            cand = date(today.year + 1, mon, int(m.group(1)))
        days.append(cand)
    # R75b（2026-12-01 邻域门禁 solo 红溯源）：逐族独立滚年（<today 进
    # 下一年）在月界翻转后把跨月/跨年区间两端推到不同年——「11月30号到
    # 12月7号」12 月起首端点滚到明年、跑出负跨度；「12月30号到1月5号」
    # 元旦区间跑出 371 天——双双 None，天数直推失效、回落行前卡弹窗
    # （2026-11-23 拍板场景回归）。collect 顺序=文本出现序（finditer 按
    # 文本序产出、掩码不改变相对序）：后端点 < 前端点时按滚年语义整体
    # +1 年，单日期/散布多日期形状不变（归一后跨度仍出 1..30 → None
    # 走既有闸），且结果与「今天」解耦。
    for _i in range(1, len(days)):
        while days[_i] < days[_i - 1]:
            try:
                days[_i] = date(days[_i].year + 1, days[_i].month, days[_i].day)
            except ValueError:  # 2月29 → 平年落 2-28
                days[_i] = date(days[_i].year + 1, days[_i].month, 28)
    if len(set(days)) < 2:
        return None
    span = (max(days) - min(days)).days + 1
    return span if 1 <= span <= 30 else None


def _decode_image_payloads(items: list[str] | None) -> list[tuple[bytes, str]]:
    """data URL 图片 → [(bytes, mime)]；非法/超重的整条丢弃，不阻塞开局。"""
    out: list[tuple[bytes, str]] = []
    for raw in (items or [])[:_MAX_START_IMAGES]:
        text = (raw or "").strip()
        if not text.startswith("data:image/"):
            continue
        try:
            head, b64 = text.split(",", 1)
            mime = head[5:].split(";", 1)[0] or "image/jpeg"
            data = base64.b64decode(b64, validate=False)
        except Exception:
            logger.warning("plan/start: bad image payload skipped")
            continue
        if not data or len(data) > _MAX_IMAGE_BYTES:
            logger.warning("plan/start: image payload dropped (size=%d)", len(data))
            continue
        out.append((data, mime))
    return out


class PlanStartRequest(BaseModel):
    cities: list[str] | None = None

    # R71b：目的地串在 API 边界归一（「西安市」→「西安」）——引擎道与
    # legacy 道的 session.cities/plan.cities 都从这里派生，入口一次收口。
    @field_validator("cities")
    @classmethod
    def _canon_cities(cls, v: list[str] | None) -> list[str] | None:
        if not v:
            return v
        from app.services.itinerary.models import canonical_city

        cleaned = [canonical_city(c) for c in v if str(c or "").strip()]
        # Drop malformed non-closure duplicates (e.g. [BJ, Shanghai, Xi'an, Shanghai]).
        out: list[str] = []
        for i, city in enumerate(cleaned):
            key = str(city or "").strip().lower()
            seen = [str(c or "").strip().lower() for c in out]
            if key not in seen:
                out.append(city)
                continue
            if len(out) > 1 and key == seen[0] and i == len(cleaned) - 1:
                out.append(city)  # legitimate round trip closure
                continue
            if i == len(cleaned) - 1:
                out = [c for c in out if str(c or "").strip().lower() != key]
                out.append(city)
        return out

    days: int | None = None
    preferences: str = ""
    city_days: dict[str, int] | None = None  # 目的地 → 停留天数（H5 每城天数）

    @field_validator("city_days")
    @classmethod
    def _canon_city_days(cls, v: dict[str, int] | None) -> dict[str, int] | None:
        if not v:
            return v
        from app.services.itinerary.models import canonical_city

        return {canonical_city(k): int(n) for k, n in v.items()}

    # 起始城市游玩天数（2026-11-22 用户拍板「起始城市也要能够选游玩日期数」）：
    # ≥1 = 出发城是真实首站（Day1..k 活动）；0/缺省 = 出发日只排交通（旧口径）
    origin_days: int | None = None
    start_date: str | None = None  # 出发日期 ISO（可空）——随快照持久化
    # 城际交通方式（2026-11-07 拍板）：auto=距离闸（>600km 航班、≤600km 火车），
    # train/flight=H5 起始页用户指定；全程城际段统一口径
    intercity_mode: Literal["auto", "train", "flight"] = "auto"
    # 段间班次号（2026-12-07 用户令）：[起始→中间1, 中间1→中间2, 中间2→结束]，
    # 空串=该段按距离自动。后端按距离选默认表查时刻，查不到再查另一张表。
    leg_numbers: list[str] | None = None
    lang: str | None = None  # 双语 P2：会话回复语言 "en"/"zh"（缺省 zh）
    # 自由输入框里那一整句（2026-11-13「重新规划却回到上次行程」）：它写出
    # 的路线优先于表单回填值——用户刚打的这句才是新设置。
    brief: str | None = None
    # 开局带图（2026-11-14「图片上有的也抽出来」）：data URL 列表，最多 4 张；
    # 后端读成地点先开确认轮，用户点选后才生成行程。
    images: list[str] | None = None
    # 行前信息（2026-11-14 用户拍板）：去程/返程班次号或当地到达·离开时刻——
    # H5 行前确认卡收集，全部可空；后端 v0 后按真实时刻落位对应城际腿。
    arrival_no: str | None = None
    arrival_time: str | None = None  # 当地到达「HH:MM」
    departure_no: str | None = None
    departure_time: str | None = None  # 当地离开「HH:MM」
    arrival_date: str | None = None  # 到达日 ISO（缺省=首日）
    departure_date: str | None = None  # 离开日 ISO（缺省=末日）
    # 行前卡标志：H5 弹过行前确认卡才置真（放宽语义 opting-in，见 PlanSession）
    intake: bool = False
    # 路线冲突确认（2026-11-14 用户拍板）：文字简报与表单参数不一致时先让用户
    # 裁决——confirm_route 确认卡回传 "brief"=按文字 / "form"=按表单。
    route_source: Literal["brief", "form"] | None = None
    # 确认卡逐条选边的落点（2026-11-14 用户三条口径）：天数/班次号由用户选定
    days_override: int | None = None
    arrival_no_override: str | None = None
    departure_no_override: str | None = None
    # 已答过的差异键（2026-11-22 用户实报「行前卡 vs 表单选了表单还再弹卡」）：
    # 覆写字段只承载「落点值」，选保留侧（用表单/保留行前卡班次）落点=请求
    # 原值、没有覆写可言——重发时同一处差异会被重新检出再弹卡，规划不自动
    # 继续。客户端把用户答过的 what 键（days/numbers/card_days）显式带回来。
    resolved_diffs: list[str] = Field(default_factory=list)
    # 规划前景点清单确认轮开关（2026-11-29 用户令「应该在下面的 CONVERSATION
    # 里互动得到 CONFIRMATION」）：H5 开局带 True——首版行程出图前先在对话区
    # 按城市列出将安排的景点让用户确认（默认预选、点掉＝排除、「未纳入」
    # 备选可点选加入）。缺省 False：旧调用方与直连接口行为零变化。
    confirm_sites: bool = False


class PlanMessageRequest(BaseModel):
    text: str = Field(min_length=1)


class PlanSitesConfirmRequest(BaseModel):
    mandatory: list[str] = Field(default_factory=list)  # 点选的必去地点名
    # R25 顺序选边（同一张站点卡）：keep=按文字日程的天下钉；replan=天气/地理重排
    sequence: str | None = None
    # 2026-12-03 用户令「每城加一个补充输入框」：城市 → 用户手填的地名
    # （清单卡上填的，前端按城回传；后端落城市映射后当必去加入）。
    extra: dict[str, list[str]] = Field(default_factory=dict)


class PlanPinRequest(BaseModel):
    pinned: bool


_agent_singleton: PlanningAgent | None = None
_sessions_singleton: PersistentPlanSessionStore | None = None


def get_planning_agent() -> PlanningAgent:
    """Process-wide lazy singleton (translate.py pattern). No amap key
    means placeholder candidates, not a 503 — planning must still deliver.

    settings 函数体内直取、不走 Depends 默认值——慢车道后台重排在 DI
    上下文外直接调本工厂（task_queue._replan_handler），裸 Depends 哨兵
    会被当实参炸出 'Depends' object has no attribute 'map_provider'
    （2026-11-07 事故门禁；写法对齐 get_plan_sessions）。"""
    global _agent_singleton
    if _agent_singleton is None:
        settings = get_settings()
        amap = build_map_client(settings) if map_ready(settings) else None
        _agent_singleton = PlanningAgent(
            get_llm_adapter(settings),
            amap_client=amap,
            # 检索链（2026-10-30 vendor_policy）：amap>tencent>baidu，缺 key 自动跳过
            search_chain=build_client_chain(settings, "search"),
            train_service=get_train_service(settings),
            # 航班与火车同构（2026-10-28）：flight_api_key 空 → Mock 占位，
            # 配置 key → VariFlight 适配器（管线零改动）。
            flight_service=build_flight_service(settings),
            time_budget_seconds=settings.solver_time_budget_seconds,
            trip_items=get_trip_item_service(),
            poi_details=get_poi_detail_store(),
            ctrip_hours=get_ctrip_hours(),
            # 雨天感知（2026-10-30）：纯 DB 读 weather_reports（每日
            # 08:10 管线全量 40 城），请求路径零外呼；读失败在
            # _rain_map 内降级为无雨，规划不受影响
            weather_lookup=partial(daily_weather_text, get_session_factory()),
        )
    return _agent_singleton


def get_plan_sessions() -> PlanSessionStore:
    """Process-wide persistent store: sessions survive uvicorn restarts."""
    global _sessions_singleton
    if _sessions_singleton is None:
        settings = get_settings()
        _sessions_singleton = PersistentPlanSessionStore(
            get_state_backend(db_path_from_url(settings.state_db_url))
        )
    return _sessions_singleton


_gate_singleton: RequestGate | None = None
_fast_lane_singleton: FastLane | None = None


def get_request_gate(settings: Settings = Depends(get_settings)) -> RequestGate:
    """§6.12 分类闸门进程级单例（translate.py 单例模式）。"""
    global _gate_singleton
    if _gate_singleton is None:
        _gate_singleton = RequestGate(
            get_flash_adapter(settings),
            intent_cache_ttl_seconds=settings.intent_cache_ttl_seconds,
            intent_cache_max_entries=settings.intent_cache_max_entries,
        )
    return _gate_singleton


def get_fast_lane(
    settings: Settings = Depends(get_settings),
    translate: TranslationService = Depends(get_translation_service),
) -> FastLane:
    """§6.12 快车道处理器单例（答案缓存 TTL/容量走 settings）。
    translate 必须走 Depends 注入——直接调 get_translation_service()
    会把裸 Depends 默认值当实参（2026-10-27 事故门禁）。"""
    global _fast_lane_singleton
    if _fast_lane_singleton is None:
        _fast_lane_singleton = FastLane(
            poi_details=get_poi_detail_store(),
            trip_items=get_trip_item_service(),
            translate=translate,
            answer_ttl_seconds=settings.fast_lane_answer_ttl_seconds,
            answer_max_entries=settings.fast_lane_answer_max_entries,
        )
    return _fast_lane_singleton


_BG_PREFETCH_TASKS: set[asyncio.Task] = set()  # 防后台任务被 GC


class PlanSaveRequest(BaseModel):
    name: str | None = None
    note: str | None = None
    # 2026-10-25 旧行程自愈：itinEdit 对没存过出发日期的行程缺省「今天」，
    # 随保存落库（None = 不改 plan 里已有的值）
    start_date: str | None = None


@router.post("/plan/{session_id}/save", status_code=201)
async def save_plan(
    session_id: str,
    request: PlanSaveRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    store: PlanSessionStore = Depends(get_plan_sessions),
    itinerary_store=Depends(get_store),
    service: ItineraryService = Depends(get_itinerary_service),
    entitlement: EntitlementService = Depends(get_entitlement_service),
    account: str | None = Depends(_account_from_auth),
    agent: PlanningAgent = Depends(get_planning_agent),
) -> dict:
    """Explicit save (2026-10-20 product rule: 行程只在用户点「💾 保存行程」
    时写入行程库). Upserts the session's working plan into the itinerary
    store (owner = device; a Bearer account claims it) and freezes one
    immutable snapshot — quota denial answers 402 with the paywall
    trigger, while the working copy stays persisted."""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="nothing_to_save")
    plan = session.plan
    # 旗时最高优先级（2026-11-14 UAT 五修）：保存即按数据库旗时纠正
    # 天安门开始时刻（含 fixed 在册被行编辑/默认值改回的），不随旧值入库。
    from app.services.agent.plan import _apply_flag_schedule

    _apply_flag_schedule(plan)
    if request.start_date and request.start_date != plan.start_date:
        plan = plan.model_copy(update={"start_date": request.start_date})
        # 换日期后必须再对齐一次（2026-11-22）：上面那次是按旧日期算的，
        # 不重跑就把旧旗时冻进冻结快照（11-25 07:10 存成 12-21 的行程）。
        _apply_flag_schedule(plan)
        session.plan = plan
        store.save(session)
        # 出发日期变更即预热票务（2026-10-28）：城市在计划里已齐，火车查询
        # 立刻开跑，下一次组装/重排直接吃缓存。
        _warm = asyncio.create_task(
            agent.prefetch_transfer_schedules(
                plan.cities,
                len(plan.days),
                request.start_date,
                getattr(session, "city_days", None),
                getattr(session, "origin_days", 0) or 0,
            )
        )
        _BG_PREFETCH_TASKS.add(_warm)
        _warm.add_done_callback(_BG_PREFETCH_TASKS.discard)
    # R93 孤儿接驳卡终闸（2026-12-04 圆明园重复腿案）：冻结快照前清掉宿主
    # 站点已不在盘面的 access-out-/access-return-/taxi-board- 卡——幽灵班车
    # 卡（1520 会话实录）不能进行程库；清到即落回会话。
    from app.services.itinerary.pipeline import drop_orphan_render_cards

    if drop_orphan_render_cards(plan):
        logger.warning("plan/save %s orphan render cards dropped", session_id)
        session.plan = plan
        store.save(session)
    # 接驳渲染卡城标终闸（2026-12-05 it-35388ff7afd7 Day3「上海」班车卡）：
    # 冻进快照前把派生卡城标对齐当天实际城市，旧盘的错标不随保存入库。
    if align_render_card_cities(plan):
        logger.warning("plan/save %s render-card cities aligned", session_id)
        session.plan = plan
        store.save(session)
    # 入库终闸（2026-10-28 变脸 x4 事故）：冻结快照前强制同站合并——
    # 任何来源（旧代码进程编辑/历史脏会话）的重复站点从此进不了行程库；
    # 合并发生时把工作副本一并存回会话。
    if dedupe_plan_visits(plan):
        session.plan = plan
        store.save(session)
    # 腿间隔终闸（2026-11-03）：零车程背靠背时刻进不了行程库——带腿
    # 重排后再冻结；钉/餐不动。
    heal_notes = heal_leg_gaps(plan)
    if heal_notes:
        for note in heal_notes:
            logger.warning("plan/save %s leg-gap heal: %s", session_id, note)
        session.plan = plan
        store.save(session)
    # 无时刻卡终闸（2026-11-03 Day4 太平森林公园案）：混合日垫底的
    # None-None 参访卡进不了行程库——非钉移除留痕，钉/餐不动；整日
    # 全未排的降级日不动（读路径不重议交付层拍板）。
    drop_notes = drop_dangling_visits(plan)
    if drop_notes:
        for note in drop_notes:
            logger.warning("plan/save %s untimed-drop: %s", session_id, note)
        plan.assumptions.extend(drop_notes)
        session.plan = plan
        store.save(session)
    # R-1（2026-12-04 拍板必去统一出口）：save 路径与 GET 路径出口必须一致——
    # drop 闸现对必去灰卡暂留（不删），这里紧接把它降级到 unplaced + 披露，
    # 不让无时刻必去灰卡冻进行程库快照。与 GET 的 demote 幂等：二次为空。
    # 点名序：save 路径用 session.must_visits，与 GET 同源。
    save_demote_notes = demote_untimed_musts(
        plan, must_order=getattr(session, "must_visits", None) or []
    )
    if save_demote_notes:
        for note in save_demote_notes:
            logger.warning("plan/save %s must-demote: %s", session_id, note)
        plan.assumptions.extend(save_demote_notes)
        session.plan = plan
        store.save(session)
    # 雨日调换终闸（2026-11-11 拍板「打开行程自动更新天气，同时根据雨
    # 天走调换逻辑」）：冻结前现查天气库——雨日不耐雨组合与干日耐雨组
    # 合对调，钉/场次/餐酒店不动，披露进 assumptions。
    rain_notes = (
        []
        if str(getattr(session, "sequence_choice", "") or "") in ("keep", "both")
        else agent.rain_rebalance_days(session)
    )
    if rain_notes:
        for note in rain_notes:
            logger.warning("plan/save %s rain-swap: %s", session_id, note)
        session.plan = plan
        store.save(session)
    # R-1（2026-12-04 拍板必去统一出口）：save 路径与 GET 路径出口必须一致——
    record = itinerary_store.get(plan.itinerary_id)
    # 2026-11-13（用户拍板「CHANGE LOG … AFTER CLICK SAVE BUTTON」）：
    # 覆盖前先留一份旧计划，保存后写逐条 diff。
    prev_plan = record.plan.model_copy(deep=True) if record is not None else None
    if record is None:
        record = ItineraryRecord(
            itinerary_id=plan.itinerary_id,
            owner_device_id=x_device_id,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            plan=plan,
        )
    else:
        record.plan = plan
        record.working_sync_version += 1
        record.updated_at = datetime.now(timezone.utc)
    if account is not None and not record.owner_account_id:
        record.owner_account_id = account
    itinerary_store.put(record)
    # 2026-11-14（用户拍板「WHEN I DO NOT SAVE TRIP, 心愿单 should not be
    # saved」的对偶）：点保存 = 本会话建的心愿草稿转正（清 draft_session_id）
    # ——从这一刻起行程中心的愿望单/已排期才看得到这些行；之后再聊出来的
    # 心愿行直接是正式行（行程已在库）。
    agent.commit_wish_drafts(session, account)
    store.save(session)
    try:
        snapshot = service.create_snapshot(
            record,
            name=request.name,
            note=request.note,
            entitlement=entitlement,
            subject_id=x_device_id,
        )
    except QuotaExceededError as exc:
        raise HTTPException(
            status_code=402,
            detail={
                "denied_reason": exc.denied_reason or "quota_exhausted",
                "paywall_trigger": exc.paywall_trigger,
            },
        ) from exc
    # 2026-11-13（陕历博仍躺心愿单案）：保存即对账看板（保存是行程入库的
    # 唯一时刻，看板必须跟着落排走）。
    agent.sync_trip_rows(session)
    # 2026-11-13（用户拍板 trip 头/明细/变更日志进库）：一次保存写三份——
    # 头（改名/最后变更/创建人）、明细（天·时段·点位·备选）、变更日志
    # （USER / USER NAME / CHANGES）。
    try:
        from app.db import get_session_factory as _sf
        from app.services.trip_changes import record_trip_change

        record_trip_change(
            _sf(),
            record,
            old_plan=prev_plan,
            new_plan=plan,
            actor_name=(account or x_device_id),
            snapshot_id=snapshot.snapshot_id,
        )
    except Exception:
        logger.warning("plan/save %s change-log failed", session_id, exc_info=True)
    return snapshot.model_dump(exclude={"plan"})


@router.post("/plan/from-itinerary/{itinerary_id}", status_code=201)
async def start_plan_from_itinerary(
    itinerary_id: str,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
    itinerary_store=Depends(get_store),
    account: str | None = Depends(_account_from_auth),
) -> dict:
    """继续修改已有行程（2026-10-20：「行程」页 ✏️ 修改）——deep-copy 该
    行程的工作副本开一个新规划会话（state=ready），对话改动照走铁律
    管线；「💾 保存行程」按原 itinerary_id 覆盖并冻结新快照。Unknown /
    foreign-owner ids answer 404（itineraries 同款防枚举）。"""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    record = _owned_record(itinerary_store, itinerary_id, x_device_id, account)
    plan = record.plan.model_copy(deep=True)
    # 2026-11-14：✏️ 修改已存行程的会话也记住 USER ID（心愿行即时落账号）
    # 同站合并开档闸（2026-10-28）：旧行程带出的重复站点（如变脸 x4）
    # 开档即合并；行程库本体由 save 终闸兜住。
    dedupe_plan_visits(plan)
    # 2026-11-13：功能上线前保存的老行程快照没有酒店卡——开档补齐
    # 「回酒店·夜间休息」与「🏨 从酒店出发」，否则继续修改时每天没有
    # 起点（用户报「看不到酒店作为出发点」）。只补「一张酒店卡都没有」
    # 的行程，已有卡（含用户删剩一张）不复活、不重复。
    if not any(
        is_hotel_night(i) or is_hotel_morning(i) for d in plan.days for i in d.items
    ):
        plan.assumptions.extend(attach_hotel_nights(plan.days))
        plan.assumptions.extend(attach_hotel_mornings(plan.days))
    # 2026-11-22（用户实录「第四天西安→北京，酒店应该住北京，测试显示西安」）：
    # 老行程快照/引擎物化的酒店卡可能带着「出发城」——开档统一按实际住哪儿
    # 拨回（占位卡才改，手输真实酒店不动）。
    # 派生接驳卡城标先对齐（2026-12-05 it-35388ff7afd7 Day3「上海」班车卡）
    align_render_card_cities(plan)
    sync_stay_cities(plan.days)
    session = PlanSession(
        session_id=uuid.uuid4().hex,
        device_id=x_device_id,
        # 2026-11-14（用户拍板「心愿单按 USER ID 出内容」）：编辑会话带账号
        account_id=account,
        # 双语 P2 补漏（2026-10-30）：会话语言随 X-Lang 请求头
        # （LangMiddleware 写入的 contextvar，与端内 L() 同源）。
        # 漏传时英文界面下「✏️ 修改」会话的编辑回合恒中文——
        # _with_lang 的英文输出指令只认 session.lang。
        lang=get_lang(),
        # 2026-11-13：记下来源行程——✏️ 修改会话里用户说出另一趟完整行程时，
        # 后端重开新会话，旧行程不被顺手改掉（「重新规划却回到上次行程」）。
        source_itinerary_id=itinerary_id,
        cities=[_canonical_city(c) for c in plan.cities],
        days=len(plan.days),
        state="ready",
        plan=plan,
        assumptions=list(plan.assumptions),
        history=[
            ChatMessage(
                role="assistant",
                content=(
                    L(
                        f"已载入行程 {itinerary_id}（{':'.join(plan.cities)}，"
                        f"{len(plan.days)} 天）。直接说要怎么改（例如：把第二天的"
                        "景点挪到第三天、加一天）；改完点「💾 保存行程」覆盖保存。",
                        f"Itinerary {itinerary_id} loaded ({':'.join(plan.cities)}, "
                        f"{len(plan.days)} days). Just say what to change (e.g. move "
                        "day-2 sights to day 3, or add a day); tap '💾 Save Itinerary' "
                        "to overwrite when done.",
                    )
                ),
            )
        ],
    )
    # 2026-11-14（故宫灰卡案）：开档即自愈必去覆盖——钉住/必去观光件
    # 无时刻的旧行程先让位清算+跨日救生（能排即排、低优先件让位），
    # 再实测腿（救生重排过的相邻对才有真腿）。
    await agent.heal_must_coverage(session)
    # 空档补点（2026-11-16 上海案）：旧行程开档也补一次——幂等（已有补点
    # 披露即跳过），反复打开不会叠加。
    await agent.fill_leftover_gaps(session)
    await agent.refresh_legs(session)
    # 旗时最高优先级（2026-11-14 UAT：载入旧行程天安门仍是 8:30）：
    # 开档即按数据库旗时纠正（含 fixed 已在册被行编辑改回的时刻）。
    from app.services.agent.plan import _apply_flag_schedule

    _apply_flag_schedule(plan)
    store.save(session)
    # 2026-11-13（陕历博仍躺心愿单案）：开档即对账看板——心愿单里已落排的
    # 翻已排期，已排期里本行程没有的回心愿单。
    agent.sync_trip_rows(session)
    body: dict = {"session_id": session.session_id, "state": session.state}
    body["plan"] = _with_free_meal_fill(_plan_for_response(session.plan), session)
    body["assumptions"] = session.assumptions
    body["violations"] = delivered_violations(body["plan"])
    return body


def _resync_engine_shuttle_timetable(session: PlanSession) -> list[str]:
    """R66 班次表重对齐读闸（2026-11-30 用户实录 Day8 四时刻矛盾：晨卡
    07:45 出发、打车行 08:15、去程卡面 09:00-10:38、明细/班次 chips 却按
    时刻表报「发车 09:30、到站 11:08」，景点 10:38 开游比班车到站早半小时）。

    根因：编辑游标能把引擎去程卡（access-out-*）的 start 挪离班次表网格
    （真实时刻表里没有那班车），也能把景点开游挪离班车到站（solver 语义
    是 visit_start==arrival，shadow 断言钉住）——卡面与明细从此各说各话，
    全链没有一道闸把它拉回真实班次。此闸=两步类级吸附：①漂离网格的去程
    卡吸回班次表（chosen_depart 用户权威优先（铁律 19），否则取 ≥start 的
    下一班，08:30 首班地板同 C-08），②景点开游钳到班车到站；两步都按
    漂移量整段平移「晨卡+去程卡+景点+其后当日非钉卡」——间隔全保，夜卡
    是收尾锚（R21）不顺延也不重叠。幂等：两步各自零漂移即零变化；钉住
    卡、无班次表盘面一律不碰。
    """
    plan = session.plan
    if plan is None:
        return []
    from app.services.agent.hotel_stays import (
        is_hotel_morning,
        is_hotel_night,
    )
    from app.services.itinerary import VisitItem
    from app.services.trip_solver.assembly.materialize import (
        OUTBOUND_CARD_PREFIX,
    )
    from app.services.trip_solver.model.c05_c08 import (
        DEFAULT_FIRST_SHUTTLE_MIN,
    )

    def _hm(raw):
        try:
            hh, mm = str(raw).split(":")[:2]
            return int(hh) * 60 + int(mm)
        except (TypeError, ValueError):
            return None

    def _mins(item):
        st = item.start_time
        return None if st is None else st.hour * 60 + st.minute

    def _bump(item, delta):
        if delta and item.start_time is not None:
            m = max(0, item.start_time.hour * 60 + item.start_time.minute + delta)
            item.start_time = time(m // 60, m % 60)
        if delta and item.end_time is not None:
            m = max(0, item.end_time.hour * 60 + item.end_time.minute + delta)
            item.end_time = time(m // 60, m % 60)

    notes: list[str] = []
    for _round in range(3):
        fix_day = None
        fix_out = None
        fix_site = None
        delta = 0
        start_min = None
        for day in plan.days:
            for item in day.items or []:
                if (
                    not (
                        isinstance(item, VisitItem)
                        and str(item.item_id or "").startswith(OUTBOUND_CARD_PREFIX)
                    )
                    or item.start_time is None
                ):
                    continue
                if getattr(item, "pinned", False):
                    continue
                site_id = str(item.item_id or "")[len(OUTBOUND_CARD_PREFIX) :]
                site = next(
                    (
                        i
                        for i in day.items or []
                        if isinstance(i, VisitItem) and i.item_id == site_id
                    ),
                    None,
                )
                if site is None or getattr(site, "pinned", False):
                    continue
                raw_times = list(
                    getattr(site, "access_depart_times", None)
                    or (site.next_leg_detail or {}).get("departures")
                    or []
                )
                table = {m for m in (_hm(r) for r in raw_times) if m is not None}
                if not table:
                    continue  # 无班次表=无网格可言，不碰
                chosen = _hm(getattr(site, "access_chosen_depart", None))
                if chosen is not None and chosen in table:
                    grid = {chosen}  # R19：用户点选班次=唯一权威
                else:
                    grid = {m for m in table if m >= DEFAULT_FIRST_SHUTTLE_MIN} or set(
                        table
                    )  # 地板滤空回全表（C-08 fail-open 同款）
                start_min = item.start_time.hour * 60 + item.start_time.minute
                ride0 = int(getattr(site, "access_ride_minutes", 0) or 0)
                last0 = int(getattr(site, "access_last_mile_minutes", 0) or 0)
                site_min0 = _mins(site)
                if (
                    start_min in grid
                    and site_min0 is not None
                    and site_min0 == start_min + ride0 + last0
                ):
                    continue  # ①②均无漂移：幂等零变化
                if chosen is not None and chosen in table:
                    target_min = chosen
                else:
                    target_min = min(
                        (m for m in grid if m >= start_min), default=min(grid)
                    )
                fix_day = day
                fix_out = item
                fix_site = site
                delta = target_min - start_min
                break
            if fix_out is not None:
                break
        if fix_out is None:
            break
        # ①班次吸附：晨卡（随班次，同 R13q 语义）+ 去程卡 + 景点 + 其后当日
        # 非钉卡整段平移；夜卡是收尾锚（R21），不顺延（尾段远早于夜卡）。
        _bump(fix_out, delta)
        for it in fix_day.items or []:
            if (
                not isinstance(it, VisitItem)
                or it is fix_out
                or it.start_time is None
                or getattr(it, "pinned", False)
                or is_hotel_night(it)
            ):
                continue
            m = it.start_time.hour * 60 + it.start_time.minute
            if m >= start_min or is_hotel_morning(it):
                _bump(it, delta)
        # ②到站开游：景点开游钳到「发车+车程+落客步行」（solver 语义），
        # 其后尾段同量平移保间隔。同址午餐/桥卡占住 [到站, 开游] 时是餐锚
        # 系统的有意落位（F-22：到站→同址餐→开游），不是漂移——让位。
        ride = int(getattr(fix_site, "access_ride_minutes", 0) or 0)
        last = int(getattr(fix_site, "access_last_mile_minutes", 0) or 0)
        arrival = (start_min + delta) + ride + last
        site_min = _mins(fix_site)
        meal_between = any(
            isinstance(it, VisitItem)
            and (it.category or "") == "food"
            and it is not fix_site
            and it.start_time is not None
            and arrival < it.start_time.hour * 60 + it.start_time.minute < site_min
            for it in fix_day.items or []
        )
        moved = bool(delta) or (
            site_min is not None and site_min != arrival and not meal_between
        )
        if site_min is not None and site_min != arrival and not meal_between:
            extra = arrival - site_min
            _bump(fix_site, extra)
            anchor = site_min
            for it in fix_day.items or []:
                if (
                    not isinstance(it, VisitItem)
                    or it is fix_out
                    or it is fix_site
                    or it.start_time is None
                    or getattr(it, "pinned", False)
                    or is_hotel_night(it)
                    or is_hotel_morning(it)
                ):
                    continue
                m = it.start_time.hour * 60 + it.start_time.minute
                if m >= anchor:
                    _bump(it, extra)
        if not moved:
            continue  # 两步都无实改：不记披露（幂等）
        notes.append(
            L(
                "第%d天 去程班次重对齐：%02d:%02d 不在班次表，已改乘"
                " %02d:%02d 并联动重排当天"
                % (
                    fix_day.day,
                    start_min // 60,
                    start_min % 60,
                    (start_min + delta) // 60,
                    (start_min + delta) % 60,
                ),
                "Day %d: outbound resynced to the %02d:%02d bus (%02d:%02d"
                " is not in the timetable); the day was re-sequenced"
                % (
                    fix_day.day,
                    (start_min + delta) // 60,
                    (start_min + delta) % 60,
                    start_min // 60,
                    start_min % 60,
                ),
            )
        )
        plan = session.plan  # 盘面已就地改写，下一轮复查其余天
    return notes


async def _heal_intercity_evening_stubs(
    session: PlanSession, agent: PlanningAgent
) -> list[str]:
    """R57 城际傍晚读闸（2026-11-29 用户令「城市交通腿放在下午/晚上
    到达，不要早上到达」）：存量会话的去程/中途城际腿还钉在早晨桩
    （mock MU1001 09:00）上——按新口径改选傍晚班（12:00-21:00 窗内
    最早，mock=17:00），受影响天非钉重排（复用改乘链
    _apply_transfer_schedule）。只认「mode=flight 且 flight_no=MU1001
    且 09:00 出发且不到达出发城」的旧桩：早回上午窗（回城日早于末日
    的既有拍板）与已改签的腿不动；幂等（改后 MU1002 不再命中）。
    R56d 补充（2026-11-29 真会话 c89b6e81 实锤 D4/D7 矛盾盘）：①目的地当天
    有钉住卡早于傍晚到达 → 保留上午桩（钉住铁律 > 傍晚偏好）；②已改傍晚
    的腿与钉住卡冲突 → 改回最早上午班；③傍晚到达后，目的地入住/夜卡顺延
    到到达之后、出发城晨卡回 08:30 日始（只动非钉系统卡）。
    """
    plan = session.plan
    if plan is None:
        return []
    origin = (plan.cities or [""])[0]
    stubs: list[tuple[str, str, str, int, int]] = []
    for day in plan.days:
        for it in day.items or []:
            if not isinstance(it, TransferItem):
                continue
            if (it.flight_no or "") != "MU1001" or it.start_time != time(9, 0):
                continue
            if origin and _normalize_city(it.to_city) == _normalize_city(origin):
                continue  # 早回上午窗=既有拍板，保持中午前到城
            stubs.append((it.item_id, it.from_city, it.to_city, it.day, it.seq or 0))
    notes: list[str] = []
    for item_id, frm, to, day_no, seq_no in stubs:
        try:
            best = await build_flight_transfer_item(
                agent._flights,
                from_city=frm,
                to_city=to,
                date=_leg_date_iso(getattr(session, "start_date", None), day_no),
                day=day_no,
                seq=seq_no,
                item_id=item_id,
                preferred_window=(time(12, 0), time(21, 0)),
            )
        except Exception:
            logger.warning(
                "plan: intercity-evening re-pick failed %s", item_id, exc_info=True
            )
            best = None
        if best is None:
            continue
        # R56d 守卫（钉住铁律 > 傍晚到达偏好）：目的地当天有钉住卡落在傍晚
        # 到达之前 → 保留原上午桩（钉住卡不可重排，先游目的地再登机是矛盾盘）。
        _day_plan = next((d for d in session.plan.days if d.day == day_no), None)
        _pinned_before = [
            x
            for x in ((_day_plan.items if _day_plan else None) or [])
            if not isinstance(x, TransferItem)
            and x.pinned
            and x.start_time
            and x.end_time
            and _normalize_city(getattr(x, "city", "") or "") == _normalize_city(to)
            and x.start_time < best.end_time
        ]
        if _pinned_before:
            if not any(
                "保留上午班" in str(a) and frm in str(a)
                for a in session.plan.assumptions
            ):
                session.plan.assumptions.append(
                    L(
                        f"目的地当日有钉住景点在傍晚到达前，城际腿保留上午班（{frm}→{to}）",
                        f"Destination-day pinned sight precedes the evening arrival; "
                        f"intercity leg kept on the morning flight ({frm}→{to})",
                    )
                )
            continue
        # R76 守卫②（生成端意图 > 傍晚偏好）：到达城当日有任何游玩内容
        # （非酒店/结构卡，与生成端 _arrival_leg_window 同一谓词）→ 保留
        # 上午桩。傍晚化会把这批内容挪出当日，而挪天不看次日归属哪城
        # （R72fp 类1「西湖挪第 2 天」）；上午班整天归到达城=首答即正确。
        # 仅出发城有内容的天才傍晚化（R57 既有口径，_stub_session 形状）。
        if _city_day_has_content(
            (_day_plan.items if _day_plan else None) or [], day_no, to
        ):
            if not any(
                "保留上午班" in str(a) and frm in str(a)
                for a in session.plan.assumptions
            ):
                session.plan.assumptions.append(
                    L(
                        f"目的地当日已有游玩安排，城际腿保留上午班（{frm}→{to}）",
                        f"Destination-day itinerary already set; intercity leg "
                        f"kept on the morning flight ({frm}→{to})",
                    )
                )
            continue
        _report, _summary, heal_notes = agent._apply_transfer_schedule(
            session,
            item_id,
            mode=best.mode,
            start_time=best.start_time,
            end_time=best.end_time,
            duration_minutes=best.duration_minutes,
            train_no=best.train_no,
            flight_no=best.flight_no,
        )
        notes.extend(heal_notes)
        session.plan.assumptions.append(
            L(
                f"城际交通时刻已按「傍晚出发、当晚到达」口径更新（{frm}→{to}）",
                f"Intercity transfer {frm}→{to} rescheduled "
                f"to the evening-arrival policy",
            )
        )

    # R56d 回改通道（有界重扫）：已改傍晚的城际腿若与目的地当天钉住卡冲突
    # （钉住卡早于到达）→ 改回最早上午班（钉住铁律 19 > 傍晚到达偏好）。
    # 改乘链会整体替换 session.plan（deepcopy 候选盘），每次链后必须重扫。
    for _round in range(4):
        _acted = False
        for _day in session.plan.days:
            for _leg in [x for x in (_day.items or []) if isinstance(x, TransferItem)]:
                if _leg.mode != "flight" or not _leg.to_city:
                    continue
                if origin and _normalize_city(_leg.to_city) == _normalize_city(origin):
                    continue  # 早回上午窗=既有拍板
                if (
                    not _leg.start_time
                    or not _leg.end_time
                    or _leg.start_time < time(12, 0)
                ):
                    continue
                _pinned_before = [
                    x
                    for x in (_day.items or [])
                    if not isinstance(x, TransferItem)
                    and x.pinned
                    and x.start_time
                    and x.end_time
                    and _normalize_city(getattr(x, "city", "") or "")
                    == _normalize_city(_leg.to_city)
                    and x.start_time < _leg.end_time
                ]
                if not _pinned_before:
                    continue
                _morning = await build_flight_transfer_item(
                    agent._flights,
                    from_city=_leg.from_city or "",
                    to_city=_leg.to_city,
                    date=_leg_date_iso(getattr(session, "start_date", None), _leg.day),
                    day=_leg.day,
                    seq=_leg.seq or 0,
                    item_id=_leg.item_id,
                    preferred_window=(time(8, 0), time(12, 0)),
                )
                if _morning is None or not _morning.start_time:
                    continue
                if _morning.start_time >= time(12, 0):
                    continue
                if _morning.end_time and _morning.end_time > min(
                    x.start_time for x in _pinned_before
                ):
                    continue  # 上午班仍压住钉住卡 → 诚实保留（不硬掰）
                agent._apply_transfer_schedule(
                    session,
                    _leg.item_id,
                    mode=_morning.mode,
                    start_time=_morning.start_time,
                    end_time=_morning.end_time,
                    duration_minutes=_morning.duration_minutes,
                    train_no=None,
                    flight_no=_morning.flight_no,
                )
                session.plan.assumptions.append(
                    L(
                        f"城际腿与当日钉住景点冲突，已改回最早上午班（{_leg.from_city}→{_leg.to_city}）",
                        f"Intercity leg conflicts with a pinned sight; reverted to "
                        f"the earliest morning flight "
                        f"({_leg.from_city}→{_leg.to_city})",
                    )
                )
                _acted = True
                break
            if _acted:
                break
        if not _acted:
            break

    # R56d pass4（傍晚班日晨卡回日始）：当天最早城际腿 ≥12:00（纯傍晚出
    # 发）时，出发城晨卡若停在清晨（旧早晨桩时代按班次回拨的 06:00）→
    # 复位日始窗口 08:30-09:00（同 R57i 二拍口径）；含上午班的天不触发
    # （06:00 赶 09:00 班次合理）。只动非钉系统卡，幂等（复位后不再命中）。
    for _day in session.plan.days:
        _leg_starts = [
            x.start_time
            for x in (_day.items or [])
            if isinstance(x, TransferItem) and x.start_time
        ]
        if not _leg_starts or min(_leg_starts) < time(12, 0):
            continue
        for _mi in [
            x
            for x in (_day.items or [])
            if not isinstance(x, TransferItem)
            and not x.pinned
            and (x.item_id or "").startswith("hotel-morning")
            and x.start_time
            and x.start_time < time(8, 30)
        ]:
            _mi.start_time = time(8, 30)
            _mi.end_time = time(9, 0)
            _mi.duration_minutes = 30
            session.plan.assumptions.append(
                L(
                    f"傍晚出发日的晨卡已复位到日始窗口（第{_day.day}天）",
                    f"Morning card on an evening-departure day reset to the "
                    f"day-start window (day {_day.day})",
                )
            )
    return notes


def _reseat_arrival_hotel_after_intercity(
    session: PlanSession, agent: PlanningAgent
) -> list[str]:
    """R57 续（2026-11-29 用户令「城市交通腿放在下午/晚上到达」）：傍晚城际
    腿改点后，到达城的酒店入住/夜卡若仍排在腿之前（时刻早于到达），按列表
    序挪到腿之后并显式落位（start=到达时刻，end=+时长）——「先飞行、后入
    住」。类级判据：VisitItem.category==hotel 且 city==transfer.to_city 且
    出发≥12:00 的腿；钉住件/餐卡/出发城件不动；幂等（挪后 start≥到达即不
    再命中）。注意须在 reanchor_hotel_cards 之后执行（reanchor 会把酒店卡
    拉回腿部之前，显式时刻落位后不再回拉）。"""
    plan = session.plan
    if plan is None:
        return []
    moves: list[tuple[int, str, list[str]]] = []
    for di, day in enumerate(plan.days):
        items = day.items or []
        xfer_idx = next(
            (
                k
                for k, i in enumerate(items)
                if isinstance(i, TransferItem)
                and i.from_city
                and i.to_city
                and i.start_time is not None
                and i.end_time is not None
                and i.start_time >= time(12, 0)
            ),
            None,
        )
        if xfer_idx is None:
            continue
        xfer = items[xfer_idx]
        to_norm = _normalize_city(xfer.to_city)
        late = [
            i.item_id
            for i in items[:xfer_idx]
            if isinstance(i, VisitItem)
            and i.category == "hotel"
            and not getattr(i, "pinned", False)
            and _normalize_city(getattr(i, "city", "") or "") == to_norm
            and (i.start_time is None or i.start_time < xfer.end_time)
        ]
        if late:
            moves.append((di, xfer.item_id, late))
    if not moves:
        return []
    candidate = plan.model_copy(deep=True)
    notes: list[str] = []
    # 既有链先行：fallback 列表序 + 酒店卡重锚（会把到达城酒店卡拉回腿部
    # 之前——随后在此显式归位并落时刻）。
    _fallback_sequence_times(candidate, keep_list_order=True)
    reanchor_hotel_cards(candidate.days)
    for di, xfer_id, late_ids in moves:
        c_day = candidate.days[di]
        c_items = c_day.items or []
        x_idx = next(
            (
                k
                for k, i in enumerate(c_items)
                if isinstance(i, TransferItem) and i.item_id == xfer_id
            ),
            None,
        )
        if x_idx is None:
            continue
        xfer_c = c_items[x_idx]
        moving = [
            i
            for i in c_items[:x_idx]
            if isinstance(i, VisitItem) and i.item_id in set(late_ids)
        ]
        if not moving:
            continue
        for i in moving:
            c_items.remove(i)
        x_idx = next(
            (
                k
                for k, i in enumerate(c_items)
                if isinstance(i, TransferItem) and i.item_id == xfer_id
            ),
            x_idx,
        )
        for off, i in enumerate(moving, start=1):
            c_items.insert(x_idx + off, i)
        for i in moving:
            dur = i.duration_minutes or 60
            base = (xfer_c.end_time.hour * 60 + xfer_c.end_time.minute) + 30 * (off - 1)
            i.start_time = time(base // 60 % 24, base % 60)
            i.end_time = time((base + dur) // 60 % 24, (base + dur) % 60)
        notes.append(
            L(
                f"第{c_day.day}天到达城酒店卡已挪到城际腿之后（先飞行、后入住）",
                f"Day {c_day.day}: arrival-city hotel card moved after the "
                f"intercity leg (fly first, check in after)",
            )
        )
    validate_plan(candidate, poi_hours=[])
    annotate_legs(candidate)
    agent._replay_measured_legs(candidate)
    session.plan = candidate
    return notes


def _has_unfilled_structural_legs(plan) -> bool:
    """R86b 快路径扫描：盘里是否还有「无班次号的结构腿」。

    判定与 fill_structural_leg_numbers 同源（xfer-* 引擎自造卡 + 班次号
    双空），保证「扫到＝确实要补」：盘里没有这种腿时读路径零 IO、零查询，
    不因一次刷新去打时刻表。用户已填班次（intake/手工端点）不算待补。
    """
    if plan is None:
        return False
    for day in getattr(plan, "days", ()) or ():
        for it in getattr(day, "items", ()) or ():
            if not isinstance(it, TransferItem):
                continue
            if it.train_no or it.flight_no:
                continue
            if str(it.item_id or "").startswith("xfer"):
                return True
    return False


@router.get("/plan/{session_id}")
async def get_plan_session(
    session_id: str,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """规划会话读取（2026-10-28）：H5 刷新/重开页面恢复行程卡用。返回前跑
    一遍实测腿刷新（annotate → 缺坐标回填 → 缓存回放 → 新对高德/百度实测），
    旧行程打开即有距离与步行信息，无需先做一次编辑。"""

    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    # R91：读闸墙钟预算起点——下面每一道「可选增强」重闸（班次回填 / 补点池
    # / 实测腿）都带它，超预算就跳，保留直线估算与下次自愈，绝不把 GET 拖死。
    _gate_deadline = monotonic() + GET_GATE_BUDGET_SECONDS
    # R25c：KEEP 会话的盘面由引擎负责（快照期已按 POI 去重、按天气选天）——
    # 读路径不再做同站合并/雨日对调，免得拆掉用户写明的整天块。
    _keep_seq = str(getattr(session, "sequence_choice", "") or "") in (
        "keep",
        "both",
    )
    # 同站合并读闸（2026-10-28 变脸 x4 事故）：历史脏数据打开即自愈，
    # 与下方实测腿刷新同模式（读路径修复 + store.save 持久化）。
    if not _keep_seq:
        dedupe_plan_visits(
            session.plan
        )  # R57 城际傍晚读闸（2026-11-29 用户令「城市交通腿放下午/晚上到达」）：
    # 存量早晨桩腿打开即改选傍晚班并重排受影响天；幂等，早回上午窗不动。
    if not _keep_seq and monotonic() < _gate_deadline:
        for note in await _heal_intercity_evening_stubs(session, agent):
            logger.warning(
                "plan/session %s intercity-evening heal: %s", session_id, note
            )
    if not _keep_seq:
        for note in _reseat_arrival_hotel_after_intercity(session, agent):
            logger.warning(
                "plan/session %s intercity-hotel-reseat: %s", session_id, note
            )
    # R66 班次表重对齐读闸（2026-11-30 Day8 实录：去程卡漂离班次表网格后
    # 卡面与明细各说各话）：打开即吸附回真实班次（幂等；网格上/钉住/无表不动）。
    for note in _resync_engine_shuttle_timetable(session):
        logger.warning("plan/session %s shuttle-resync: %s", session_id, note)

    # 腿间隔读闸（2026-11-03 Day2 大明宫→城墙 15:00 零车程事故）：
    # 11-02 前旧兜底产物带腿重排自愈，钉/餐不动，装不下留空披露。
    # R39c：keep/both=引擎盘，跳过（引擎的接驳链/顺延口径读闸不认）。
    if not _keep_seq:
        for note in heal_leg_gaps(session.plan):
            logger.warning("plan/session %s leg-gap heal: %s", session_id, note)
    # R87 腿窗让位读闸：城际腿禁窗（腿始−90~腿末+90）内的卡（含钉卡）
    # 重排到腿前/落地后——存量会话打开即自愈；引擎原生语义（keep/both
    # 同跑：keep 锁天不锁时刻，物理不可行时刻不属于用户权威），幂等。
    from app.services.trip_solver.assembly.materialize import (
        enforce_travel_gaps,
        reseat_cards_inside_transfer_window,
    )

    for note in reseat_cards_inside_transfer_window(session.plan):
        logger.warning("plan/session %s xfer-window reseat: %s", session_id, note)
        if note not in (session.plan.assumptions or []):
            session.plan.assumptions.append(note)
    # R87 级联收口：reseat 挪出的卡可能撞上后一张卡（0 分钟贴排）——
    # 同一读闸内按铁律 7 顺延后续卡（钉卡挪不动则整日回滚，交校验器
    # 诚实点名），与装配出口同一函数，幂等（生产会话 ts-20261203225021
    # 探针实证：reseat 单跑治 2×rule4 造 2×rule7，组合后 0 errors）。
    for note in enforce_travel_gaps(
        session.plan,
        manual_priority_names(session) or None,
        manual_wish_names(session) or None,
    ):
        logger.warning("plan/session %s travel-gap enforce: %s", session_id, note)
        if note not in (session.plan.assumptions or []):
            session.plan.assumptions.append(note)
    # 无时刻卡读闸（2026-11-03 Day4 太平森林公园案）：旧会话混合日的
    # None-None 参访卡（垫在 19:30 演出之后、腿标注画巨腿）打开即清
    # ——非钉移除留痕；钉（build 期必打钉）铁律 19 不动；整日全未排
    # 的降级日不清（骨架会话不能被读闸读穿成空壳）。
    drop_notes = drop_dangling_visits(session.plan)
    if drop_notes:
        for note in drop_notes:
            logger.warning("plan/session %s untimed-drop: %s", session_id, note)
        session.plan.assumptions.extend(drop_notes)
    # 越午夜溢出读闸（2026-12-06 it-5f87bf5a8859 Day7 M50 00:13 案）：
    # 凌晨 <04:00 的观光卡是前一晚顶过午夜的溢出，不是当天第一站——与
    # 23:00 假条目同口径移出转想排并披露。幂等：移出件无时刻。
    from app.services.agent.plan import _evict_past_midnight_sights

    for note in _evict_past_midnight_sights(session.plan):
        logger.warning("plan/session %s past-midnight evict: %s", session_id, note)
        if note not in (session.plan.assumptions or []):
            session.plan.assumptions.append(note)
    # 观光日终读闸（2026-12-09）：旧会话/引擎盘把日间观光排到 21:00 之后
    # （田子坊 22:43 / 外滩 00:43 实录）——打开即与入场闸同源收口。必去
    # 清时刻由下方 _audit_must_coverage 的 rescue 顶进白天窗。
    from app.services.agent.plan import _evict_past_day_end_sights

    for note in _evict_past_day_end_sights(session.plan):
        logger.warning("plan/session %s day-end evict: %s", session_id, note)
        if note not in (session.plan.assumptions or []):
            session.plan.assumptions.append(note)
    # 雨日调换读闸（2026-11-11 拍板「天气真值每日漂移，打开行程自动更
    # 新天气，同时根据雨天走调换逻辑」）：现查天气库——雨日不耐雨组合
    # 与干日耐雨组合对调，钉/场次/餐酒店不动；双语披露进 assumptions。
    if not _keep_seq:
        for note in agent.rain_rebalance_days(session):
            logger.warning("plan/session %s rain-swap: %s", session_id, note)
    # 空档补点读闸（2026-11-16 上海案）：开页只治「上午空着」——晨卡先回
    # 08:30 日始，上午空出来的天按类型多样性补点；无空上午的行程零成本空转，
    # 绝不在刷新时往行程里加新卡。R39c：引擎盘不给读路径加卡。
    if not _keep_seq:
        await agent.fill_leftover_gaps(
            session, morning_only=True, deadline=_gate_deadline
        )
    await agent.refresh_legs(session, deadline=_gate_deadline)
    # 覆盖审计要在 save 之前跑（2026-11-17）：所有端点都是先落库再组响应，
    # 只在响应层审计会让披露/清脏不落库——GET 是持久化主路径，幂等可重入。
    # 白天入场闸读闸（2026-11-17 二拍）同位落库：越闸非钉普通观光卡退回
    # 无时刻+披露（幂等；豁免面与 solver.generic_entry_cap 同源）。
    session.plan.assumptions.extend(enforce_entry_gate(session.plan))
    # 接驳渲染卡城标读闸（2026-12-05 it-35388ff7afd7 Day3「上海」班车卡）：
    # 引擎物化旧盘把 9 天 [北京,西安,上海] 的第 3 天班车卡标成上海，H5 天头
    # 「第 3 天 · 上海」——打开即按当天实际城市拨正派生卡（幂等，不动真站点）。
    align_render_card_cities(session.plan)
    # 住宿卡收口（2026-11-22 二拍）：GET 也是恢复口——老快照的酒店卡城/
    # 时刻可能是按错城算出来的（D5 晨卡 05:15 = 用西安酒店算北京班车）。
    # 只动占位卡、幂等；城真被拨正的那天，晨卡时刻同步复位到日始窗口。
    sync_stay_cities(session.plan.days)
    _audit_must_coverage(session)
    # 升旗锚读闸（R18，2026-11-22 用户令「不可能没有升旗时间」）：GET 是
    # 刷新/重开页面的唯一恢复口，此前独缺这一道——其它出站口（生成首屏 /
    # 消息回合 / 开档 / 保存）都跑过旗时对齐，刷新一次就只剩行编辑后的
    # 旧时刻，卡上再无升旗。幂等（有 fixed 即按真值纠正）。
    from app.services.agent.plan import _apply_flag_schedule

    _apply_flag_schedule(session.plan)
    # R39d：heal 可能补出午/晚餐卡（补卡晚于 refresh_legs 的 annotate），
    # 落库前补一次「只补缺腿」的腿——新卡（颐和园→12:00 午饭）才有腿；
    # 已有实测腿（leg_source=amap）原样保留。
    # R86b（2026-12-04）：R86 编辑缝回填上线**之前**已被打坏的盘，刷新即
    # 自愈——GET 是 H5 刷新/重开页面的唯一恢复口，也是这类盘的唯一活路。
    # 生产会话 ts-20261203225021285855（10 天 北京/成都/重庆/上海）实测：
    # 编辑重解出的 xfer-* 腿只剩 08:30 占位、无班次号/车站，而 assumptions
    # 里还留着开局缝的旧「自动选定 MU1001/G2445」行。口径与四条引擎缝
    # 完全一致（同一个 helper）：只动无号 xfer 腿，用户已填班次不覆盖，
    # 查不到班就保留占位卡不造号；无此类腿立即返回（零 IO 快路径）。
    # 幂等：补完班次号即不再命中，重复刷新不重复查表。
    if _has_unfilled_structural_legs(session.plan) and monotonic() < _gate_deadline:
        try:
            from app.services.trip_solver.leg_numbers import (
                fill_structural_leg_numbers,
            )

            # 用户班次优先：命中后对应腿已有号，自动回填会自然跳过，
            # 同一 25s 读闸预算内不再为这些腿重复查一遍时刻表。
            try:
                from app.services.trip_solver.user_leg_numbers import (
                    apply_user_leg_numbers,
                )

                _uln = list(getattr(session, "leg_numbers", None) or [])
                if _uln:
                    _unotes = await apply_user_leg_numbers(
                        session.plan,
                        leg_numbers=_uln,
                        cities=list(getattr(session, "cities", None) or []),
                        city_days=dict(getattr(session, "city_days", None) or {}),
                        origin_days=int(getattr(session, "origin_days", 0) or 0),
                        days=int(getattr(session, "days", 0) or 0),
                        start_date=getattr(session, "start_date", None),
                        trains=getattr(agent, "_trains", None),
                        flights=getattr(agent, "_flights", None),
                        assumptions=session.assumptions,
                        deadline=_gate_deadline,
                    )
                    if _unotes:
                        session.assumptions.extend(_unotes)
            except Exception:
                logger.warning("plan/get: user leg numbers failed", exc_info=True)
            _heal_leg_notes = await fill_structural_leg_numbers(
                session.plan,
                start_date=getattr(session, "start_date", None),
                trains=getattr(agent, "_trains", None),
                flights=getattr(agent, "_flights", None),
                assumptions=session.assumptions,
                deadline=_gate_deadline,
            )
            if _heal_leg_notes:
                session.assumptions.extend(_heal_leg_notes)
                logger.info(
                    "plan/get %s leg heal: %d note(s)",
                    session_id,
                    len(_heal_leg_notes),
                )
        except Exception:
            # 读路径绝不因回填失败而 5xx：占位卡照常下发，下回刷新再试。
            logger.warning("plan/get: leg backfill failed", exc_info=True)
    annotate_legs(session.plan, only_missing=True)
    _save_session(agent, store, session)
    return _plan_turn_body(session, None, None)


def _next_monday_beijing_iso() -> str:
    """下一个周一（ISO，东八区墙钟）——与 H5 nextMondayBeijingIso 同口径。

    2026-11-03 拍板：开始日期默认下周一（当天出发来不及订票/预约）。这里给
    后端补齐用，保证与表单上显示的那一天一致。
    """
    today = (datetime.now(timezone.utc) + timedelta(hours=8)).date()
    ahead = (7 - today.weekday()) or 7  # 周一 0 → 7 天后；周日 6 → 1 天后
    return (today + timedelta(days=ahead)).isoformat()


def _plan_start_site_confirm_body(session: PlanSession) -> dict:
    """景点清单确认轮的 /plan/start 响应体——生成前候选卡与生成后确认卡共用。

    生成前卡（site_list_preconfirm）还没排行程，这里不能碰 plan 字段；H5
    只按 state + sites + site_groups 出卡（planRenderReply 先于行程卡分支）。
    """
    body: dict = {"session_id": session.session_id, "state": session.state}
    gated_sites = _site_status_gate(session, session.pending_sites)
    body["sites"] = gated_sites
    body["sites_source"] = session.pending_sites_source
    body["site_cities"] = {
        n: _canonical_city((getattr(session, "site_cities", None) or {}).get(n, ""))
        for n in _site_card_names(session)
    }
    body["site_kinds"] = {
        n: (getattr(session, "site_kinds", None) or {}).get(n, "sight")
        for n in _site_card_names(session)
    }
    body["site_names_en"] = _site_names_en_payload(session)
    if session.pending_sites_source == "plan":
        # 按城市分组 + 心愿单面 + 每城「未纳入」备选 + 每城容量。
        body["site_groups"] = _site_groups_payload(session)
        body["site_capacity"] = _site_capacity_payload(session)
    # R25：文字日程（site_days 非空）→ 同一张卡上问顺序选边
    _sd = {
        str(n): int(d)
        for n, d in (getattr(session, "site_days", None) or {}).items()
        if str(n) in set(gated_sites) and isinstance(d, int) and d > 0
    }
    if _sd:
        body["sequence_ask"] = {
            "days": _sd,
            "options": ["keep", "replan", "both"],
        }
    if session.history and session.history[-1].role == "assistant":
        body["reply"] = session.history[-1].content
    body["clarify"] = clarify_questions(session)
    return body


@router.post("/plan/start")
async def start_plan(
    request: PlanStartRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
    account: str | None = Depends(_account_from_auth),
) -> dict:
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    # 行前卡闸门取证（2026-11-23 用户第三次实报「信息给足仍弹窗」）：把进线
    # 报文与判定依据打成一行 INFO——此前只有 usage 日志（path/status），
    # 无法从日志判断弹窗到底由哪个字段缺失触发，修一次猜一次。
    logger.info(
        "plan/start req: dev=%s cities=%s days=%s start=%s arr_date=%s "
        "dep_date=%s route_src=%s intake=%s brief=%r pref=%r",
        x_device_id,
        request.cities,
        request.days,
        request.start_date,
        request.arrival_date,
        request.departure_date,
        request.route_source,
        request.intake,
        (request.brief or "")[:120],
        (request.preferences or "")[:120],
    )
    # 行前卡只在「文字输入且信息不足」时弹出（2026-11-15 用户拍板）：文字里
    # 读得出出发日期=信息足够，直接生成；读不出且行前卡信息也没给 → 先弹卡
    # （state=intake，不开会话）。
    brief_text = (request.brief or "").strip()
    # H5 开局把自由输入折进 preferences（2026-11-17 ZHUJIAZUI 案）：表单
    # 没填城市/天数时，日期天数从 preferences 原句里读——文字里说了就不
    # 再弹行前卡。表单齐全时仍只看 brief，不打扰表单用户。
    pref_text = (
        (request.preferences or "").strip()
        if not request.cities and not request.days
        else ""
    )
    fact_text = brief_text or pref_text
    if find_urls(fact_text):  # 链接流不走行前卡（链接自己进读点管线）
        fact_text = ""
    # 日期专用文本（2026-11-23 用户再拍板「IF I INPUT ENOUGH INFORMATION,
    # THERE SHOULD BE NO POP UP WINDOW」）：上面 pref_text 为「表单用户不
    # 打扰」在 cities/days 已填时置空，但 H5 常规路径会把自由输入折进
    # preferences——起止日期写在那里同样是用户给足的信息，不能因为表单
    # 有值就装没看见、再弹行前卡。这里只用于日期/天数读取，不参与路线
    # diff（文字路线仍只认 brief，避免偏好文本误触发 confirm_route）。
    pref_raw = (request.preferences or "").strip()
    date_text = brief_text
    # brief 读不出日期时把 preferences 并进来（2026-11-23 用户实报）：H5 把
    # 城市写在主输入、日期写在偏好栏时，只取 brief 会漏掉日期再弹行前卡。
    if pref_raw and (not date_text or _parse_text_start_date(date_text) is None):
        date_text = f"{date_text} {pref_raw}".strip() if date_text else pref_raw
    if find_urls(date_text):
        date_text = ""
    text_date = _parse_text_start_date(date_text) if date_text else None
    parsed_brief = _trip_brief(brief_text) if brief_text else None
    text_days = parsed_brief[1] if parsed_brief else None
    if text_days is None and date_text:
        text_days = _parse_days(date_text)
    # 起止日期区间 ⇒ 天数（2026-11-23 用户拍板「IF I INPUT ENOUGH
    # INFORMATION, THERE SHOULD BE NO POP UP WINDOW」）：文字给了起止
    # 两个日期就是完整信息，天数=首末跨度正则直推——LLM 429/不可用
    # 不再把完整信息弹成行前卡。区间天数只喂生成（range_days），不折
    # 进 request.days：卡跨度差异时避免与「days」行重复出「card_days」行。
    range_days: int | None = None
    if text_days is None and date_text:
        range_days = _text_date_span_days(date_text)
        if range_days is not None:
            text_days = range_days
    # 文字明说的天数
    # 文字明说的天数（拍板③「行前卡信息和文字不同要摆差异」的文字侧）：
    # 正则口径（brief 天数 → 原句天数兜底）。下面「单日期⇒一日游」只是行前
    # 卡闸门的推断，不算文字陈述——用户在卡上挑了别的跨度不算和文字打架，
    # 不进差异（2026-11-17「文字 2 天、弹窗 1 天没确认」案）。
    stated_days = text_days
    # 只写了一个日期 ⇒ 一日游（2026-11-17 用户拍板「IT MEANS ONLY ONE DAY
    # TRIP」）；写了起止两个日期仍按缺天数处理，行前卡照弹。
    if (
        text_date is not None
        and text_days is None
        and not request.days
        and _count_text_dates(date_text) <= 1
    ):
        text_days = 1
    # 2026-11-23 三拍（用户原话「IF I INPUT ENOUGH INFORMATION, THERE SHOULD
    # BE NO POP UP WINDOW」，实报「弹的是行前卡」）：表单已经把路线给定（城市
    # +天数）却没带出发日期——H5 老壳缓存仍按 v123 的
    # `PLAN.startDate = intake.start_date || ""` 发请求，或用机 webview 的
    # date 控件没落值，表单上明明有日期，后端只收到城市/天数 → 两道闸都会把
    # 它弹回行前卡。表单本身默认下周一（2026-11-03 拍板），后端按同一口径
    # 补齐并在 assumptions 披露，不再弹卡。
    # 判据只看「路线是否已由表单给定」：城市+天数齐就是够——brief/preferences
    # 里多写一句（带娃、慢节奏）不改变路线，不能因此把已填好的表单当信息不
    # 足。纯文字开局（cities/days 都空）不适用：那种情况日期只能从文字里读，
    # 读不出该问。必须放在两道闸之前，否则第一道闸已经把 start_date 当缺失。
    _has_link = find_urls(f"{brief_text} {pref_raw}")
    _defaulted_start = False
    # 2026-11-23 用户实报「贴文字让 LLM 读点，必填的日期没问」：长文本会进
    # LLM 读点流程（_mine_brief_sites 的 LLM 通道，≥ _MIN_BRIEF_TEXT）→
    # site_confirm 必达交互轮，日期是行程必填信息，缺了要先弹行前卡收集，
    # 不能被「默认下周一」静默吞掉。短偏好句（带娃、慢节奏——本日早些拍板
    # 「表单给足信息不弹卡」）与路线声明不在此列，默认口径保持不变。
    _will_mine_sites_via_llm = (
        bool(brief_text)
        and len(brief_text) >= _MIN_BRIEF_TEXT
        and not find_urls(brief_text)
        and not _brief_is_route_declaration(brief_text, request.cities)
    )
    if (
        not request.start_date
        and not request.arrival_date
        and request.cities
        and (request.days or request.city_days)
        and not request.images
        and not _has_link
        and not _will_mine_sites_via_llm
    ):
        request = request.model_copy(update={"start_date": _next_monday_beijing_iso()})
        _defaulted_start = True
        logger.info(
            "plan/start: 表单开局缺出发日期，按下周一 %s 起排（dev=%s）",
            request.start_date,
            x_device_id,
        )
    # 信息不足=缺「任何必填项」（2026-11-15 用户拍板二拍「不止是出发日期」）：
    # 文字读不出出发日期、或读得出日期却读不出天数/结束日 → 都弹行前卡
    # （响应带 start_date_hint，卡上的开始日期用文字日期预填）。
    # 表单已给 days（H5 常规开局）时天数不缺——不再因为读不出原句天数
    # 就白弹卡；唯一还要补的是出发日期。
    # 出发日期三源（2026-11-23「4 天贴文仍被弹卡」案）：文字读出、
    # 请求自带（H5 常规携带/上一程会话回填 start_date）、卡上到达日——
    # 任一在即不算缺日期；缺的只剩天数且文字/表单都读不出才弹卡。
    _req_has_date = bool(request.start_date) or bool(request.arrival_date)
    insufficient = (text_date is None and not _req_has_date) or (
        text_days is None and not request.days
    )
    if (
        request.route_source is None
        and date_text
        # 出发日期+天数都已给足才跳过 LLM（自然语言「三晚」还要 LLM 读天数）；
        # 只有日期没天数仍属信息不足，不能默默按 0 天生成。
        and not (request.start_date and (request.days or request.city_days))
        and not request.arrival_date
        and not request.departure_date
        and insufficient
    ):
        # LLM 先读懂日期/天数（2026-11-17 拍板「LLM UNDERSTAND DATE, TIME
        # DURATION ETC」）：正则读不出的（next Friday / around New Year /
        # 三晚）交给 LLM；LLM 也读不出才弹行前卡。
        facts = await agent.trip_facts_from_llm(date_text) or {}
        if text_date is None and facts.get("start_date"):
            text_date = str(facts["start_date"])
        if text_days is None and facts.get("days"):
            text_days = int(facts["days"])
        elif (
            text_date is not None
            and text_days is None
            and not request.days
            and _count_text_dates(date_text) <= 1
        ):
            text_days = 1
        insufficient = (text_date is None and not _req_has_date) or (
            text_days is None and not request.days
        )
        if insufficient:
            logger.info(
                "plan/start gate=intake: dev=%s date_text=%r text_date=%s "
                "text_days=%s req_days=%s req_start=%s",
                x_device_id,
                date_text[:120],
                text_date,
                text_days,
                request.days,
                request.start_date,
            )
            return {"state": "intake", "start_date_hint": text_date}
        if facts.get("city") and not request.cities:
            # LLM 读出的城市一并预填——agent.start 不再二次读句（一次 LLM
            # 读出全部事实，直接灌引擎）。
            request = request.model_copy(update={"cities": [str(facts["city"])]})
    if text_date and not request.start_date:
        request = request.model_copy(update={"start_date": text_date})
    # 行前卡提交后的天数推导（2026-11-15 用户实报「填了开始/结束日期还问玩
    # 几天」）：request.days 缺省且卡给了到达/离开日期 → 天数=跨度，不再追问。
    if not request.days and request.arrival_date and request.departure_date:
        try:
            span = (
                date.fromisoformat(str(request.departure_date)[:10])
                - date.fromisoformat(str(request.arrival_date)[:10])
            ).days + 1
            if span >= 1:
                request = request.model_copy(update={"days": span})
        except ValueError:
            pass
    # 差异确认（2026-11-14 用户拍板三条）：①表单没填+有文字 → 默认按文字；
    # ②表单和文字都填了 → 摆出差异让用户确认；③行前卡信息和文字不同 → 同样
    # 摆出差异。统一收集 diffs，任何一条且用户还没选边 → confirm_route。
    parsed = (
        _trip_brief(request.brief)
        if (request.brief and request.brief.strip())
        else None
    )
    diffs: list[dict] = []
    resolved: list[str] | None = None
    if parsed is not None and request.cities and request.route_source is None:
        resolved = _resolve_brief_cities(
            [_normalize_city(c) for c in parsed[0]], request.cities
        )
        # 区间推导的天数与 brief 明说天数同级参与 text vs form 对比
        # （拍板②：表单和文字都填了 → 摆出差异让用户确认）。
        text_days_claim = parsed[1] if parsed[1] is not None else range_days
        if {_normalize_city(c) for c in resolved} != {
            _normalize_city(c) for c in request.cities
        } or (
            text_days_claim is not None
            and request.days
            and text_days_claim != request.days
        ):
            diffs.append(
                {
                    "what": "route",
                    "text": {"cities": resolved, "days": parsed[1]},
                    "intake": {"cities": request.cities, "days": request.days},
                }
            )
    card_span = None
    if request.arrival_date and request.departure_date:
        try:
            card_span = (
                date.fromisoformat(str(request.departure_date)[:10])
                - date.fromisoformat(str(request.arrival_date)[:10])
            ).days + 1
        except ValueError:
            card_span = None
    if (
        stated_days
        and card_span
        and stated_days != card_span
        and request.days_override is None
        and "days" not in request.resolved_diffs
    ):
        # 文字天数 vs 行前卡日期跨度（用户拍板③：行前卡信息和文字不同也要摆）。
        # 文字侧用 stated_days：brief 只认正则明说的天数，客户端丢简报把它折
        # 进 preferences 时照样比得上（2026-11-17「文字 2 天、弹窗 1 天没确
        # 认」案）；days_override=确认卡已选边，不再二次弹卡。
        diffs.append({"what": "days", "text": stated_days, "intake": card_span})
    text_nos = _extract_transport_numbers(request.brief)
    card_nos = [
        n
        for n in (
            (request.arrival_no or "").strip().upper(),
            (request.departure_no or "").strip().upper(),
        )
        if n
    ]
    if (
        text_nos
        and {n.upper() for n in text_nos} != set(card_nos)
        and request.arrival_no_override is None
        and request.departure_no_override is None
        and "numbers" not in request.resolved_diffs
    ):
        # 班次差异；覆写=确认卡已选边（选文字班次的落点），不再二次弹卡
        diffs.append({"what": "numbers", "text": text_nos, "intake": card_nos})
    if (
        card_span
        and request.days
        and card_span != request.days
        and request.days_override is None
        and "card_days" not in request.resolved_diffs
    ):
        # 行前卡日期跨度 vs 表单天数（用户改过行前卡结束日期时如实呈现）；
        # days_override=确认卡已选边，不再二次弹卡
        diffs.append({"what": "card_days", "intake": card_span, "form": request.days})
    if diffs and request.route_source is None:
        return {
            "state": "confirm_route",
            "diffs": diffs,
            "text_route": {
                "cities": resolved or [],
                "days": stated_days,
            },
            "form_route": {"cities": request.cities, "days": request.days},
            # 行前卡回显（2026-11-23 用户实报「卡→差异确认→选完又弹卡」）：
            # 确认卡选边后客户端要重发一枪 /plan/start，但行前卡值只存在客户端
            # 快照里——快照丢了日期，重发就缺必填出发日期，后端只好再弹一次空
            # 卡。把本轮收到的日期/班次原样回显，客户端补齐后重发即可直达生成。
            # 纯回显，不参与任何判定。
            "intake": {
                k: v
                for k, v in (
                    ("start_date", request.start_date),
                    ("arrival_date", request.arrival_date),
                    ("arrival_time", request.arrival_time),
                    ("arrival_no", request.arrival_no),
                    ("departure_date", request.departure_date),
                    ("departure_time", request.departure_time),
                    ("departure_no", request.departure_no),
                )
                if v
            },
        }
    # 用户在确认卡上选了边：brief=按文字路线（表单参数作废，路线全从文字解析）；
    # form=按表单参数（文字只当偏好文本，不再当简报改写路线）。
    if request.route_source == "brief":
        # 按文字路线：表单参数作废，但出发城上下文仍传给 start——简报只报
        # 目的地时出发城沿用表单（2026-11-13「成都 3 天」口径）；分城天数
        # 作废（city_days=None），文字天数才能生效。起始城天数同作废
        # （文字路线暂无「出发城玩几天」语法，2026-11-22）。
        start_cities = request.cities
        # 文字路线：文字明说天数（词句/骨架）优先，区间次之——与
        # 本分支注释「表单参数作废，文字天数才能生效」对齐（2026-11-23）。
        start_days = stated_days or range_days or request.days or 0
        start_brief = request.brief
        start_city_days = None
        start_origin_days = None
    elif request.route_source == "form":
        start_cities = request.cities
        start_days = request.days or 0
        start_brief = None
        start_city_days = request.city_days
        start_origin_days = request.origin_days
    else:
        start_cities = request.cities or []
        # 文字明说的天数（词句/行程骨架）在表单/区间都缺省时兜底进生成
        # （2026-11-23「Day1..Day4 贴文塌 1 天」案：此前在此处被丢弃，
        # 只剩 legacy 二次解析救援）。
        start_days = request.days or range_days or stated_days or 0
        start_brief = request.brief
        start_city_days = request.city_days
        start_origin_days = request.origin_days
    # R8（2026-11-18 拍板「全量切引擎」）：确认卡 override=用户已选边，
    # 折算后透传给引擎——与 legacy agent.start 的 session 落位同口径
    # （days_override 同时作废分城天数）。
    ts_days = (
        max(1, int(request.days_override)) if request.days_override else start_days
    )
    ts_city_days = {} if request.days_override else start_city_days
    ts_arrival_no = (
        str(request.arrival_no_override).strip().upper()
        if request.arrival_no_override
        else request.arrival_no
    )
    ts_departure_no = (
        str(request.departure_no_override).strip().upper()
        if request.departure_no_override
        else request.departure_no
    )
    # R18 续（2026-11-22 用户拍板「date is mandatory field」）：出发日期必填。
    # 纯表单提交（城市+天数、日期空、无 brief/preferences 文字）此前绕过行
    # 前卡闸直接生成——升旗/天气/订票预热全失去日期锚（天安门回落 06:30 且
    # 无披露）。行前卡信息里的到达日可以先折成出发日；走到生成这一步还没有
    # 出发日期的一律回行前卡，不再放行。链接/带图流豁免（确认轮由 agent.
    # start 开，日期随读点/行前卡补齐；2026-11-15 拍板「链接流不走行前卡」）。
    if not request.start_date and request.arrival_date:
        request = request.model_copy(update={"start_date": request.arrival_date})
    # 连路线信息都没有的空开局（{}）仍走 legacy clarify（它会连城市/天数
    # 一起问，2026-11-15 口径）；有路线信息才轮到「日期必填」闸。
    _no_route_info = not (
        request.cities
        or request.days
        or request.city_days
        or (request.brief or "").strip()
        or (request.preferences or "").strip()
    )
    if (
        not request.start_date
        and not request.images
        and not _has_link
        and not _no_route_info
    ):
        return {"state": "intake", "start_date_hint": text_date}
    # 2026-12-05（用户令「initial planning take too long. fix」）：纯表单
    # + confirm_sites 开局此前必进 CP-SAT 缝先跑完整生成（生产 /plan/start
    # 实测 90.7s），完了才由 _save_session 开生成后确认卡。这里复用 legacy
    # agent.start(confirm_sites_first=True) 同款 fast path：plan-less 会话
    # → open_site_list_preconfirm 从候选主池秒级出卡，用户确认后由
    # _confirm_preplan 才跑一次完整生成（legacy / 引擎缝各自按既有口径收口）。
    # 链接 / 带图 / brief 读点轮要先跑自己的确认卡，不能抢它们的卡，故排除。
    preconfirm_session: PlanSession | None = None
    if (
        request.confirm_sites
        and not request.images
        and not _has_link
        and not _will_mine_sites_via_llm
        and not (start_brief or "").strip()
        and start_cities
        and ts_days > 0
        and request.start_date
    ):
        try:
            from app.services.lang_ctx import SUPPORTED

            _cand = PlanSession(
                session_id=uuid.uuid4().hex,
                device_id=x_device_id,
                account_id=account,
                cities=[_normalize_city(c) for c in start_cities if c and c.strip()],
                days=ts_days,
                preferences=request.preferences or "",
                start_date=request.start_date,
                city_days={
                    _normalize_city(k): v
                    for k, v in (ts_city_days or {}).items()
                    if isinstance(v, int) and v >= 1
                },
                origin_days=max(0, int(start_origin_days or 0)),
                intercity_mode=(
                    request.intercity_mode
                    if request.intercity_mode in ("train", "flight")
                    else "auto"
                ),
                leg_numbers=[
                    str(x).strip().upper() for x in (request.leg_numbers or [])
                ][:3],
                lang=request.lang if request.lang in SUPPORTED else None,
                arrival_no=(ts_arrival_no or "").strip().upper() or None,
                arrival_time=(request.arrival_time or "").strip() or None,
                departure_no=(ts_departure_no or "").strip().upper() or None,
                departure_time=(request.departure_time or "").strip() or None,
                arrival_date=(request.arrival_date or "").strip() or None,
                departure_date=(request.departure_date or "").strip() or None,
                intake_done=bool(request.intake),
                confirm_sites=True,
            )
            _cand.history.append(
                ChatMessage(
                    role="user",
                    content=(
                        f"帮我规划行程：{_cand.days} 天，"
                        f"城市：{'、'.join(_cand.cities) or '（城市未定）'}；"
                        f"偏好：{_cand.preferences or '无'}"
                    ),
                )
            )
            if agent.open_site_list_preconfirm(_cand):
                preconfirm_session = _cand
            else:
                logger.info(
                    "plan/start: preconfirm declined; seam/legacy serves "
                    "(dev=%s cities=%s days=%s)",
                    x_device_id,
                    start_cities,
                    ts_days,
                )
        except Exception:
            logger.warning(
                "plan/start preconfirm site list open failed; seam/legacy serves",
                exc_info=True,
            )
    if preconfirm_session is not None:
        if _defaulted_start:
            # 默认下周一不是用户给的日期；卡片不显 assumptions，落会话随
            # 确认后的首版行程一起披露（与正常生成首屏同口径）。
            preconfirm_session.assumptions.append(
                L(
                    f"表单未提供出发日期，已按下周一 {request.start_date} 起排；"
                    "要换日期，改表单「开始日期」重新规划即可。",
                    f"No start date was supplied, so the trip starts "
                    f"{request.start_date} (next Monday) by default — change the "
                    "start date in the form to re-plan.",
                )
            )
        _save_session(agent, store, preconfirm_session)
        logger.info(
            "plan/start: preconfirm served in fast path (dev=%s sid=%s sites=%s)",
            x_device_id,
            preconfirm_session.session_id,
            len(preconfirm_session.pending_sites),
        )
        return _plan_start_site_confirm_body(preconfirm_session)
    # P3 seam (F-35/F-42, default legacy = zero behavior change): when
    # TRIP_SOLVER=cpsat and the serving stack is ready, generate through
    # the model engine in a worker thread; any failure falls back to the
    # legacy cascade with a disclosure (M8 rollback shape).
    trip_session = None
    trip_outcome = None
    # R59b：缝是否真的尝试过（形状闸/旗通过）——尝试过而未承接时必须
    # 披露，绝不静默换管线（c89b6e81 案实证：引擎解完、legacy 收尾、
    # 会话零披露；交接条件本身另案排查）。
    seam_attempted_local = False
    # 2026-11-21 成都环球中心案（心愿单被引擎缝吞掉）：R8 全量切引擎后，
    # 纯开局走 generate_session_via_trip_solver(musts=[]) 硬编码空必去，
    # 绕开 legacy 的 _generate_v0 → _absorb_wishlist——行程中心心愿单里属于
    # 本次城市的心愿（如「成都环球中心」city=成都）静默不进规划、也无披露。
    # 走缝前复用同一权威吸收逻辑（城市闸/排除/meta/跨城披露），把结果并进
    # musts 交给引擎；跨城跳过披露随会话带出。legacy 路径不受影响（它自己
    # 在 _generate_v0 里吸收），这里只在引擎缝分支生效。
    seam_wish_musts: list[str] = []
    # 2026-12-04：心愿来源标记——区分「对话框点名」与「心愿单吸收」的
    # must_visits，清单轮按此分档（手填/对话 > 心愿单 > 已排 > 备选）。
    seam_wish_names: list[str] = []
    seam_wish_notes: list[str] = []
    # D-12（2026-12-03）：开局 brief 点名必去（在下方引擎缝内同源解析，
    # 与 musts/披露同生命周期；不进缝时恒空）。
    seam_brief_musts: list[str] = []
    try:
        from app.services.trip_solver.entry import (
            ENGINE_CPSAT,
            engine_flag,
            seam_plain_shape,
            serving_ready,
            set_seam_attempted,
        )
        from app.services.trip_solver.live import (
            _intake_day_no,
            generate_session_via_trip_solver,
        )

        if (
            engine_flag() == ENGINE_CPSAT
            and serving_ready()[0]
            # R60 形状闸全开（2026-11-29 用户令「EVERYTHING SHOULD GO
            # TO CP-SAT」）：映射类字段（城际方式/班次 override/行前卡
            # 标志）透传直连；brief/带图的读点确认轮在上游 api 层完成，
            # 生成阶段不再分流 legacy。分城天数（C-17）与起始城停留
            # （C-17 shift，2026-11-22 拆闸）均已进引擎。
            and seam_plain_shape(
                brief=start_brief,
                images=request.images,
                arrival_date=request.arrival_date,
                departure_date=request.departure_date,
                start_date=request.start_date,
                days=ts_days,
                cities=start_cities,
                origin_days=start_origin_days,
            )
        ):
            # 二期：本请求已由 api 缝尝试引擎——_generate_v0 重解钩子
            # 不再重试（防双跑/双披露）；失败回落由缝自带披露
            set_seam_attempted()
            seam_attempted_local = True

            # 复用 agent 的心愿吸收（与 legacy _generate_v0 同一函数）：构造
            # 轻会话只带设备/城市，读心愿单得到本行程城市心愿名 + 跨城披露。
            # 取返回值即可，不污染引擎缝随后自建的真正规划会话。
            try:
                wish_probe = PlanSession(
                    session_id="wish-absorb-probe",
                    device_id=x_device_id,
                    cities=list(start_cities or []),
                    account_id=account,
                )
                seam_wish_musts, seam_wish_notes = await agent._absorb_wishlist(
                    wish_probe
                )
                seam_wish_names = list(
                    getattr(wish_probe, "absorbed_wish_names", None) or []
                )
            except Exception:
                logger.warning("plan/start seam wishlist absorb failed", exc_info=True)
                seam_wish_musts, seam_wish_notes, seam_wish_names = [], [], []

            # D-12（2026-12-03）：开局 brief 点名必去进引擎缝。此前点名解析
            # 只在 live.py 从 preferences 收（:1974），R60 闸翻转后 brief 直
            # 达缝、preferences 不再折入——brief-only 的「必去外滩、西湖」
            # 静默丢失。同源调现成 _restart_named_musts（不新写解析逻辑），
            # 与心愿单去重；「不去 X」否定短语（解析会连否定词一起捞出，
            # 如「必去外滩、不去西湖」→ 不去西湖）用现成否定闸剔除。
            try:
                from app.services.agent.plan import (
                    _NEGATION_CUES,
                    _negated_brief_sites,
                )

                _brief_named = _restart_named_musts(
                    start_brief or "",
                    store=get_poi_detail_store(),
                    cities=list(start_cities or []),
                )
                _brief_canon = [
                    s
                    for s in (str(n or "").strip() for n in _brief_named)
                    if s and not any(s.startswith(cue) for cue in _NEGATION_CUES)
                ]
                # 同一名字在别处又被否定（如「必去西湖，但不去西湖」）也剔除
                _brief_neg = set(_negated_brief_sites(start_brief or "", _brief_canon))
                _wish_have = {str(m or "").strip() for m in seam_wish_musts}
                seam_brief_musts = [
                    n
                    for n in dict.fromkeys(_brief_canon)
                    if n not in _brief_neg and n not in _wish_have
                ]
            except Exception:
                logger.warning(
                    "plan/start seam brief named-must parse failed", exc_info=True
                )
                seam_brief_musts = []

            # R13q（gap #1）：引擎侧餐饮候选搜索补位——legacy `_assemble_plan`
            # 按餐窗调 recommend_restaurants，CP-SAT 此前只顶已有 food 行。
            # async 侧预取（DB 荐点 + amap，legacy 同源、默认关），随缝入
            # 快照；任何失败在 prefetch 内降级空列表，绝不拦生成。
            _food_rows: list[dict] = []
            try:
                from app.services.trip_solver.enrich_food import prefetch_food_rows

                _food_rows = await prefetch_food_rows(
                    cities=list(start_cities or []),
                    amap_client=getattr(agent, "_amap", None),
                    store=get_poi_detail_store(),
                    enabled=get_settings().plan_restaurant_search_enabled,
                )
            except Exception:
                logger.warning("plan/start: food prefetch failed", exc_info=True)

            def _ts_generate():
                return generate_session_via_trip_solver(
                    device_id=x_device_id,
                    cities=list(start_cities or []),
                    days=ts_days or 0,
                    start_date=request.start_date,
                    # D-12：心愿单必去 + brief 点名必去同源并入（dict.fromkeys
                    # 去重，顺序心愿单优先、brief 追加；引擎绑定链按名落卡）。
                    musts=list(dict.fromkeys([*seam_wish_musts, *seam_brief_musts])),
                    store=get_poi_detail_store(),
                    # R13j：live 引擎雨天约束接线（此前两缝均不传
                    # weather_lookup——legacy 有天气/corpus 有 baked 天气、
                    # 唯独 live 引擎瞎排雨天）。同 legacy 注入口径
                    # （agent._weather_lookup=api:255 同款 partial）。
                    weather_lookup=partial(daily_weather_text, get_session_factory()),
                    preferences=request.preferences or "",
                    # R57d：简报原文随缝透传（day1 出发时刻解析需要 brief 源）
                    brief=request.brief or "",
                    arrival_time=request.arrival_time,
                    departure_time=request.departure_time,
                    arrival_no=ts_arrival_no,
                    departure_no=ts_departure_no,
                    intercity_mode=request.intercity_mode,
                    city_days=dict(ts_city_days) if ts_city_days else None,
                    # 2026-11-22 起始城停留拆闸：origin_days 语义已进引擎
                    # （C-17 shift 窗 + 到达端点右移 k+1）——随缝透传，
                    # 不再回落 legacy。
                    origin_days=start_origin_days or 0,
                    lang=request.lang,
                    # R13p（2026-11-22 审计修复）：原始行前日期也随缝落地——
                    # 重排 _session_snapshot 从会话 arrival_date/departure_date
                    # 用 _intake_day_no 重算中途转移日，只传 arrival_day 不够。
                    arrival_date=request.arrival_date,
                    departure_date=request.departure_date,
                    # R9-2：中途转移日——行前日期折天序入快照（C-05 地板/
                    # 顶盖挪到该日；端点日=None 保持旧形状）
                    arrival_day=_intake_day_no(
                        request.arrival_date,
                        request.start_date,
                        ts_days or 0,
                        1,
                    ),
                    departure_day=_intake_day_no(
                        request.departure_date,
                        request.start_date,
                        ts_days or 0,
                        ts_days or 1,
                    ),
                    food_rows=_food_rows,
                )

            trip_session, trip_outcome = await asyncio.to_thread(_ts_generate)
            # R13q（gap #2 挂账）：引擎结构腿自动回填真实车次/航班号——
            # 只在引擎已服务时跑；用户已填班次（intake/manual）由 helper
            # 内部跳过。失败保留占位卡，不造号、不拦生成。
            if trip_session is not None and trip_session.plan is not None:
                try:
                    from app.services.trip_solver.leg_numbers import (
                        fill_structural_leg_numbers,
                        leg_numbers_budget_seconds,
                    )

                    # 用户班次与自动回填共用一条墙钟预算：用户号先落，
                    # 命中腿已有号码后自动回填自然跳过，避免同一腿查两遍。
                    _leg_deadline = monotonic() + leg_numbers_budget_seconds()
                    try:
                        from app.services.trip_solver.user_leg_numbers import (
                            apply_user_leg_numbers,
                        )

                        _uln = list(getattr(trip_session, "leg_numbers", None) or [])
                        if _uln:
                            _unotes = await apply_user_leg_numbers(
                                trip_session.plan,
                                leg_numbers=_uln,
                                cities=list(
                                    getattr(trip_session, "cities", None) or []
                                ),
                                city_days=dict(
                                    getattr(trip_session, "city_days", None) or {}
                                ),
                                origin_days=int(
                                    getattr(trip_session, "origin_days", 0) or 0
                                ),
                                days=int(getattr(trip_session, "days", 0) or 0),
                                start_date=getattr(trip_session, "start_date", None),
                                trains=getattr(agent, "_trains", None),
                                flights=getattr(agent, "_flights", None),
                                assumptions=trip_session.assumptions,
                                deadline=_leg_deadline,
                            )
                            if _unotes:
                                trip_session.assumptions.extend(_unotes)
                    except Exception:
                        logger.warning(
                            "plan/start: user leg numbers failed", exc_info=True
                        )
                    _leg_notes = await fill_structural_leg_numbers(
                        trip_session.plan,
                        start_date=trip_session.start_date,
                        trains=getattr(agent, "_trains", None),
                        flights=getattr(agent, "_flights", None),
                        assumptions=trip_session.assumptions,
                        deadline=_leg_deadline,
                    )
                    if _leg_notes:
                        trip_session.assumptions.extend(_leg_notes)
                    # R13q 挂账「实测腿配额/时延决策」= opt-in（默认关，
                    # 读侧 refresh_legs 仍兜），开则生成期有界回填并暖缓存。
                    from app.services.trip_solver.leg_numbers import (
                        enrich_measured_legs_if_enabled,
                    )

                    await enrich_measured_legs_if_enabled(agent, trip_session.plan)
                except Exception:
                    logger.warning("plan/start: leg backfill failed", exc_info=True)
    except Exception:
        logger.exception("plan/start trip_solver seam failed; legacy serves")
    if trip_session is None:
        # R79（2026-12-02）：缝未承接必须留痕——闸未过/引擎回落两路都要
        # 能一眼归因（c04b81f7 生产实录 decline 零日志，归因耗一夜）。
        # import 失败路径由上方 exception 日志归因，此处闸值取不到时
        # 如实标 import-failed。
        try:
            _gate = (
                engine_flag(),
                serving_ready()[0],
                seam_plain_shape(
                    brief=start_brief,
                    images=request.images,
                    arrival_date=request.arrival_date,
                    departure_date=request.departure_date,
                    start_date=request.start_date,
                    days=ts_days,
                    cities=start_cities,
                    origin_days=start_origin_days,
                ),
            )
        except Exception:
            _gate = ("import-failed", "-", "-")
        logger.warning(
            "plan/start: seam did not serve, legacy takes over "
            "(gate_engine=%r gate_ready=%r gate_shape=%r attempted=%r "
            "outcome_engine=%r outcome_fallback=%r disclosures=%r)",
            _gate[0],
            _gate[1],
            _gate[2],
            seam_attempted_local,
            getattr(trip_outcome, "engine", None),
            getattr(trip_outcome, "fallback", None),
            [
                str(d.get("zh", ""))[:40]
                for d in (getattr(trip_outcome, "disclosures", None) or [])
            ],
        )
    if trip_session is not None:
        session = trip_session
    else:
        # R12 质量营救（2026-11-19 用户拍板）：引擎失败 → agent.start
        # （legacy）服务 + 缝披露随附（下方 append）——绝不静默。
        try:
            session = await agent.start(
                device_id=x_device_id,
                cities=start_cities,
                days=start_days,
                preferences=request.preferences or "",
                city_days=start_city_days,
                origin_days=start_origin_days,
                start_date=request.start_date,
                intercity_mode=request.intercity_mode,
                leg_numbers=[
                    str(x).strip().upper() for x in (request.leg_numbers or [])
                ][:3],
                lang=request.lang,
                brief=start_brief,
                arrival_no=request.arrival_no,
                arrival_time=request.arrival_time,
                departure_no=request.departure_no,
                departure_time=request.departure_time,
                arrival_date=request.arrival_date,
                departure_date=request.departure_date,
                intake=request.intake,
                days_override=request.days_override,
                arrival_no_override=request.arrival_no_override,
                departure_no_override=request.departure_no_override,
                images=_decode_image_payloads(request.images),
                # 换设备登录心愿归属：会话创建即带账号，legacy
                # _generate_v0 → _absorb_wishlist 能按 owner_account_id 读行
                account_id=account,
                # 生成前清单确认轮（2026-12-04 用户令「引擎别让各城景点
                # 候选卡等 3 分钟」）：开局带 confirm_sites 时先秒级出候选
                # 卡，完整生成推迟到用户确认之后。
                confirm_sites_first=bool(request.confirm_sites),
            )
        except PoiStoreUnavailableError:
            # 库降级（DB 锁存+空内存）不出占位假行程——干净 503 让前端
            # 提示稍后重试（2026-10-25 占位事故门禁）。
            logger.warning("plan/start poi_store_unavailable")
            raise HTTPException(status_code=503, detail="poi_store_unavailable")
        except LLMError as exc:
            # LLMError messages are sanitized (never contain the API key).
            logger.exception("plan/start llm_error: %s", exc)
            raise HTTPException(status_code=502, detail="llm_error") from exc
        if (
            trip_outcome is not None
            and getattr(trip_outcome, "fallback", False)
            and trip_outcome.disclosures
        ):
            # R12：legacy 营救的披露随附（绝不静默换引擎）
            session.assumptions.append(trip_outcome.disclosures[0].get("zh", ""))
            # R19（2026-11-23 兵马俑案）：缝回落 legacy 时点名必去不丢。
            # 引擎缝从 preferences 收「必去」类短语（live 与 message 换局
            # 缝同源 _restart_named_musts），legacy 回落路径此前不带——
            # 回落会话 must_visits 空、必去只剩软偏好，覆盖审计整链盲
            # （隔离实例 C3 探针实锤：陕历博被 geo 闸移出后无横幅、无
            # 想去 chip）。同源抽取并进会话 must_visits，紧随其后的
            # _audit_must_coverage 营救/让位/披露链照常兜底；缝未尝试
            # （形状闸/旗未开）不折叠——纯 legacy 口径不变。
            try:
                _fb_musts = _restart_named_musts(
                    request.preferences or "",
                    store=get_poi_detail_store(),
                    cities=list(start_cities or []),
                )
            except Exception:
                logger.warning(
                    "plan/start fallback named-must parse failed", exc_info=True
                )
                _fb_musts = []
            if _fb_musts:
                session.must_visits = list(
                    dict.fromkeys([*(session.must_visits or []), *_fb_musts])
                )
        if seam_attempted_local and not (
            trip_outcome is not None
            and getattr(trip_outcome, "fallback", False)
            and trip_outcome.disclosures
        ):
            # R59b：缝尝试过、引擎未承接、又没有标准回落披露——补一条
            # 事实披露（绝不静默；engine 侧交接条件另案排查）。
            session.assumptions.append(
                "求解引擎未能承接本次生成，行程由现行管线生成（口径不变）"
            )
    # 2026-11-14（用户拍板「心愿单/已排期按 USER ID 出内容」）：会话记住
    # 登录账号——会话里建的心愿行落 owner_account_id
    session.account_id = account or session.account_id
    # 景点清单确认轮开关随会话走（2026-11-29）：后续回合据此判断是否开轮。
    session.confirm_sites = bool(request.confirm_sites)
    # 2026-11-21 心愿吸收披露：引擎缝成功时把 absorbed/skip 带出（legacy
    # 路径已在 _generate_v0 自报，不重复）。must_visits 也补记，供后续
    # message/replan 的 _session_snapshot 继续认这些心愿为必去。
    if trip_session is not None and (seam_wish_musts or seam_wish_notes):
        session.must_visits = list(
            dict.fromkeys([*(session.must_visits or []), *seam_wish_musts])
        )
        if seam_wish_names:
            session.absorbed_wish_names = list(
                dict.fromkeys([*(session.absorbed_wish_names or []), *seam_wish_names])
            )
        if seam_wish_musts:
            session.assumptions.append(
                L(
                    "已从行程中心心愿单带入必去：" + "、".join(seam_wish_musts),
                    "Must-visits brought in from the trip-center wishlist: "
                    + "、".join(seam_wish_musts),
                )
            )
        if seam_wish_notes:
            session.assumptions.extend(seam_wish_notes)
    # D-12：brief 点名必去的带入披露（仿上方心愿单披露；仅引擎承接时出，
    # 回落分支由 R19 的 _restart_named_musts 折叠另行负责，不重复）。
    # must_visits 引擎已随 musts 入快照会话（live.py:2088），此处只补披露。
    if trip_session is not None and seam_brief_musts:
        session.assumptions.append(
            L(
                "已从简报带入必去：" + "、".join(seam_brief_musts),
                "Must-visits brought in from the brief: " + "、".join(seam_brief_musts),
            )
        )
    # R13o③（R13n 审计）：升旗锚接 start 缝尾——旗时最高优先（2026-11-14
    # UAT 拍板）此前只接在 save/from-itinerary 开档缝，全新引擎会话首屏
    # 不跑升旗链（北京新单天安门排 12:00 中午场）。幂等（R12-G 重叠推平
    # 已内建）。
    if session.plan is not None:
        from app.services.agent.plan import _apply_flag_schedule

        _apply_flag_schedule(session.plan)
    # 同款：save 前审计，生成首屏的披露/清脏直接落库（下方响应层的
    # _audit_must_coverage 保留为兜底，幂等无副作用）。
    # 白天入场闸读闸同位：生成首屏的越闸卡先清时刻再落库。
    if session.plan is not None:
        session.plan.assumptions.extend(enforce_entry_gate(session.plan))
        # 城市日一致性出站闸（2026-11-22 上海→西安→北京案）：生成首屏
        # 不许把北京景点排进西安天、上海外滩排进北京天——落库前最后收口。
        for _note in _enforce_city_coherence(session.plan):
            if _note not in session.plan.assumptions:
                session.plan.assumptions.append(_note)
            if _note not in session.assumptions:
                session.assumptions.append(_note)
    _audit_must_coverage(session)
    _save_session(agent, store, session)
    body: dict = {"session_id": session.session_id, "state": session.state}
    if session.plan is not None:
        # 餐卡与紧邻景点的通勤腿（2026-11-15）：/plan/start 自己组响应、
        # 不走 _plan_turn_body，出站闸在这里也跑一次（幂等）。
        session.plan.assumptions.extend(_open_meal_leg_gaps(session.plan))
        # 白天入场闸读闸同款出站闸：生成首屏同样不允许越闸开场。
        session.plan.assumptions.extend(enforce_entry_gate(session.plan))
        # 必去覆盖审计同款出站闸：生成响应首屏也不允许必去无声消失。
        _audit_must_coverage(session)
    if session.state == "clarify":
        body["clarify"] = clarify_questions(session)
        return body
    if session.state == "site_confirm":
        return _plan_start_site_confirm_body(session)
    # R25d：both 选边后的引擎自排版会话号（H5 据此渲染「查看引擎版」）
    if getattr(session, "alt_session_id", None):
        body["alt_session_id"] = session.alt_session_id
        body["alt_role"] = getattr(session, "alt_role", None) or "primary"
    if session.state == "resto_confirm":
        body["restos"] = [r.model_dump() for r in session.pending_restos]
        if session.history and session.history[-1].role == "assistant":
            body["reply"] = session.history[-1].content
    body["plan"] = _with_free_meal_fill(_plan_for_response(session.plan), session)
    # 缺日期补齐的披露（2026-11-23）：默认下周一不是用户给的日期，必须写在
    # assumptions 里，不能让「下周一」悄悄成为行程起点。
    if _defaulted_start:
        _note = L(
            f"表单未提供出发日期，已按下周一 {request.start_date} 起排；"
            "要换日期，改表单「开始日期」重新规划即可。",
            f"No start date was supplied, so the trip starts "
            f"{request.start_date} (next Monday) by default — change the "
            "start date in the form to re-plan.",
        )
        if session.plan is not None and _note not in session.plan.assumptions:
            session.plan.assumptions.append(_note)
        if _note not in session.assumptions:
            session.assumptions.append(_note)
        body["plan"] = _with_free_meal_fill(_plan_for_response(session.plan), session)
    body["assumptions"] = session.assumptions
    body["violations"] = delivered_violations(body["plan"])
    return body


@router.post("/plan/{session_id}/message")
async def message_plan(
    session_id: str,
    request: PlanMessageRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
    gate: RequestGate = Depends(get_request_gate),
    fast_lane: FastLane = Depends(get_fast_lane),
    tasks: TaskStore = Depends(get_task_store),
    account: str | None = Depends(_account_from_auth),
) -> dict:
    """§6.12 双车道分流的消息回合：闸门分类 → 快车道直答 / 慢车道入队
    「已受理」/ 主车道走完整 agent 管线。每回合记 lane + 耗时指标。"""

    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    # 2026-11-14（用户拍板「心愿单按 USER ID 出内容」）：会话记住登录账号
    session.account_id = account or session.account_id
    # R28b（2026-11-24 用户令「继续开发」，live 实测）：站点/餐厅确认轮里用户在
    # 回答卡片——此前「按我写的顺序」被车道分类判成重排意图直接入队异步
    # 重排，根本到不了 _answer_site_confirm（选择静默丢失）。确认轮的消息就是在回答
    # 卡片，不进换局闸/车道分类，直接交 agent 对话入口（含链接读取）。
    if session.state in ("site_confirm", "resto_confirm") and not find_urls(
        request.text
    ):
        try:
            session, reply, change = await agent.message(session, request.text)
        except PoiStoreUnavailableError:
            logger.warning("plan/message poi_store_unavailable")
            raise HTTPException(status_code=503, detail="poi_store_unavailable")
        except LLMError as exc:
            logger.exception("plan/message llm_error: %s", exc)
            raise HTTPException(status_code=502, detail="llm_error") from exc
        if session.plan is not None and not consume_fast_turn(session.session_id):
            await agent.refresh_legs(session)
        _save_session(agent, store, session)
        body = _plan_turn_body(session, reply, change)
        body["lane"] = {"lane": "main", "intent": "confirm_round"}
        return body
    # 换局闸（2026-11-13「重新规划却回到上次行程」）：这句话本身是另一趟完整
    # 行程（换城市/换天数）时重开会话出新车，旧行程一个字段都不动；必须先于
    # 车道分类——否则慢车道会把「重新规划」当后台重排塞回旧行程。
    brief = agent.new_trip_brief(session, request.text)
    if brief is not None:
        restart_cities, restart_days = brief
        # 二期（消息轮换引擎，2026-11-18）：换局语句重开的新行程走模型
        # 引擎——纯路线声明或点名长句 + auto 城际（会话班次/语言随缝透
        # 传）。点名长句由 _restart_named_musts 离线读「必去」类短语进
        # musts，绑定走快照绑定链（精确名→文本匹配→骨架兜底，缝不吞
        # 点、B-01）；短语读不出/引擎失败仍落 legacy（读点确认轮管线）。
        restart_named_musts: list[str] = []
        try:
            restart_named_musts = _restart_named_musts(
                request.text,
                store=get_poi_detail_store(),
                cities=list(restart_cities or []),
            )
        except Exception:
            logger.exception("plan/message restart named-must parse failed")
        # 景点清单确认轮开关随「重开一局」走（2026-11-29）：新会话沿用旧会话
        # 的开局开关，首版行程同样先出清单确认。
        _keep_site_list = bool(getattr(session, "confirm_sites", False))
        trip_session = None
        trip_outcome = None
        restart_wish_musts: list[str] = []
        restart_wish_names: list[str] = []
        restart_wish_notes: list[str] = []
        try:
            from app.services.trip_solver.entry import (
                ENGINE_CPSAT,
                engine_flag,
                serving_ready,
                set_seam_attempted,
            )
            from app.services.trip_solver.live import (
                generate_session_via_trip_solver,
            )

            # R13q：换局缝同 gap #1 补位（餐饮候选预取，失败降级空）。
            _restart_food_rows: list[dict] = []
            try:
                from app.services.trip_solver.enrich_food import prefetch_food_rows

                _restart_food_rows = await prefetch_food_rows(
                    cities=list(restart_cities or []),
                    amap_client=getattr(agent, "_amap", None),
                    store=get_poi_detail_store(),
                    enabled=get_settings().plan_restaurant_search_enabled,
                )
            except Exception:
                logger.warning(
                    "plan/message restart: food prefetch failed", exc_info=True
                )

            if (
                engine_flag() == ENGINE_CPSAT
                and serving_ready()[0]
                and (
                    _restart_route_only(request.text, restart_cities)
                    or restart_named_musts
                )
                and (session.intercity_mode or "auto") == "auto"
            ):
                # 二期：换局缝已尝试引擎——回落 restart_with_brief 内的
                # _generate_v0 钩子不再重试
                set_seam_attempted()

                # 2026-11-22（换局缝吞心愿案）：与 start 缝同口径——换局
                # 重开同样吸收行程中心心愿单。此前 musts 只带点名短语，
                # 引擎成功时心愿静默不进规划、失败回落 legacy 反而吸收
                # （restart_with_brief → _generate_v0），行为分叉。复用
                # 同一权威吸收函数（城市闸/exclusion/跨城披露）。
                try:
                    wish_probe = PlanSession(
                        session_id="wish-absorb-probe-restart",
                        device_id=session.device_id,
                        cities=list(restart_cities or []),
                        account_id=account or session.account_id,
                    )
                    (
                        restart_wish_musts,
                        restart_wish_notes,
                    ) = await agent._absorb_wishlist(wish_probe)
                    restart_wish_names = list(
                        getattr(wish_probe, "absorbed_wish_names", None) or []
                    )
                except Exception:
                    logger.warning(
                        "plan/message restart seam wishlist absorb failed",
                        exc_info=True,
                    )
                    restart_wish_musts, restart_wish_notes, restart_wish_names = (
                        [],
                        [],
                        [],
                    )

                def _ts_restart():
                    # R13k：镜像 legacy restart_with_brief 的 fresh-start
                    # 语义——旧行程的行前信息（班次/时刻）不带入新局
                    # （此前引擎缝多传 session.arrival_*/departure_*：
                    # 换城市重启带着旧航班号=与 legacy 分歧；且传了
                    # no/time 却不传 arrival_day（_intake_day_no 只在
                    # start 缝算）——参数集自相矛盾）。
                    return generate_session_via_trip_solver(
                        device_id=session.device_id,
                        cities=list(restart_cities or []),
                        days=restart_days or session.days or 0,
                        start_date=session.start_date,
                        # 点名短语 + 心愿单（同一权威吸收，去重不双卡）
                        musts=list(
                            dict.fromkeys([*restart_named_musts, *restart_wish_musts])
                        ),
                        store=get_poi_detail_store(),
                        weather_lookup=partial(
                            daily_weather_text, get_session_factory()
                        ),
                        preferences=request.text,
                        lang=session.lang,
                        food_rows=_restart_food_rows,
                    )

                trip_session, trip_outcome = await asyncio.to_thread(_ts_restart)
                if trip_session is not None and trip_session.plan is not None:
                    try:
                        from app.services.trip_solver.leg_numbers import (
                            fill_structural_leg_numbers,
                            leg_numbers_budget_seconds,
                        )

                        _leg_deadline = monotonic() + leg_numbers_budget_seconds()
                        try:
                            from app.services.trip_solver.user_leg_numbers import (
                                apply_user_leg_numbers,
                            )

                            _uln = list(
                                getattr(trip_session, "leg_numbers", None) or []
                            )
                            if _uln:
                                _unotes = await apply_user_leg_numbers(
                                    trip_session.plan,
                                    leg_numbers=_uln,
                                    cities=list(
                                        getattr(trip_session, "cities", None) or []
                                    ),
                                    city_days=dict(
                                        getattr(trip_session, "city_days", None) or {}
                                    ),
                                    origin_days=int(
                                        getattr(trip_session, "origin_days", 0) or 0
                                    ),
                                    days=int(getattr(trip_session, "days", 0) or 0),
                                    start_date=getattr(
                                        trip_session, "start_date", None
                                    ),
                                    trains=getattr(agent, "_trains", None),
                                    flights=getattr(agent, "_flights", None),
                                    assumptions=trip_session.assumptions,
                                    deadline=_leg_deadline,
                                )
                                if _unotes:
                                    trip_session.assumptions.extend(_unotes)
                        except Exception:
                            logger.warning(
                                "plan/message: user leg numbers failed", exc_info=True
                            )
                        _leg_notes = await fill_structural_leg_numbers(
                            trip_session.plan,
                            start_date=trip_session.start_date,
                            trains=getattr(agent, "_trains", None),
                            flights=getattr(agent, "_flights", None),
                            assumptions=trip_session.assumptions,
                            deadline=_leg_deadline,
                        )
                        if _leg_notes:
                            trip_session.assumptions.extend(_leg_notes)
                        from app.services.trip_solver.leg_numbers import (
                            enrich_measured_legs_if_enabled,
                        )

                        await enrich_measured_legs_if_enabled(agent, trip_session.plan)
                    except Exception:
                        logger.warning(
                            "plan/message restart: leg backfill failed", exc_info=True
                        )
        except Exception:
            logger.exception("plan/message restart seam failed; legacy serves")
        if trip_session is not None:
            session = trip_session
            session.account_id = account or session.account_id
            session.confirm_sites = _keep_site_list
            # 换局缝心愿披露（与 start 缝同款）：引擎只带 plan.assumptions，
            # absorbed/skip 需 API 层补上卡；must_visits 已由 live.py 用
            # 合并后的 musts 写好，这里只做去重兜底。
            if restart_wish_musts or restart_wish_notes:
                session.must_visits = list(
                    dict.fromkeys([*(session.must_visits or []), *restart_wish_musts])
                )
                if restart_wish_names:
                    session.absorbed_wish_names = list(
                        dict.fromkeys(
                            [*(session.absorbed_wish_names or []), *restart_wish_names]
                        )
                    )
                if restart_wish_musts:
                    session.assumptions.append(
                        L(
                            "已从行程中心心愿单带入必去："
                            + "、".join(restart_wish_musts),
                            "Must-visits brought in from the trip-center "
                            "wishlist: " + ", ".join(restart_wish_musts),
                        )
                    )
                if restart_wish_notes:
                    session.assumptions.extend(restart_wish_notes)
            reply = L(
                "已按你刚说的新行程重开一局："
                f"{'→'.join(session.cities) or '（城市待定）'}，"
                f"{session.days or '?'} 天（上一趟行程没有被改动）。",
                "Started a new trip from your latest message: "
                f"{' → '.join(session.cities) or '(city TBC)'}, "
                f"{session.days or '?'} days "
                "(the previous itinerary was left untouched).",
            )
            _save_session(agent, store, session)
            body = _plan_turn_body(session, reply, None)
            body["new_trip"] = True
            body["lane"] = {
                "lane": "main",
                "intent": "new_trip",
                "engine": "cpsat",
            }
            return body
        # R12（换局营救）：引擎失败 → restart_with_brief（legacy）服务
        # + 披露随附（旧会话原样不动的语义不变——重开新会话）。
        try:
            session, reply = await agent.restart_with_brief(
                session, request.text, brief
            )
        except PoiStoreUnavailableError:
            logger.warning("plan/message poi_store_unavailable")
            raise HTTPException(status_code=503, detail="poi_store_unavailable")
        except LLMError as exc:
            logger.exception("plan/message llm_error: %s", exc)
            raise HTTPException(status_code=502, detail="llm_error") from exc
        if (
            trip_outcome is not None
            and getattr(trip_outcome, "fallback", False)
            and trip_outcome.disclosures
        ):
            # R12：legacy 营救的披露随附
            session.assumptions.append(trip_outcome.disclosures[0].get("zh", ""))
            # R19（2026-11-23 兵马俑案）：换局缝回落 legacy 时点名必去
            # 同样不丢——restart_with_brief 走 self.start(preferences=text)，
            # 必去短语只剩软偏好、审计盲。同源抽取并进 must_visits，
            # _plan_turn_body 里的覆盖审计照常兜底。
            try:
                _fb_musts = _restart_named_musts(
                    request.text,
                    store=get_poi_detail_store(),
                    cities=list(session.cities or []),
                )
            except Exception:
                logger.warning(
                    "plan/message fallback named-must parse failed", exc_info=True
                )
                _fb_musts = []
            if _fb_musts:
                session.must_visits = list(
                    dict.fromkeys([*(session.must_visits or []), *_fb_musts])
                )
        session.confirm_sites = _keep_site_list
        _save_session(agent, store, session)
        body = _plan_turn_body(session, reply, None)
        body["new_trip"] = True
        body["lane"] = {"lane": "main", "intent": "new_trip"}
        return body
    metrics = get_lane_metrics()
    started = monotonic()

    decision = await gate.classify(request.text)

    if decision.lane is Lane.fast:
        answer = await fast_lane.answer(session, request.text, decision.intent)
        if answer is not None:
            session.history.append(ChatMessage(role="user", content=request.text))
            session.history.append(ChatMessage(role="assistant", content=answer.text))
            store.save(session)
            metrics.record(
                "fast",
                ttft_ms=(monotonic() - started) * 1000.0,
                intent=decision.intent,
                source=decision.source,
            )
            body = _plan_turn_body(session, answer.text, None)
            body["lane"] = {"lane": "fast", "intent": decision.intent}
            return body
        # 快车道答不出（宁缺毋错）：落主车道继续，不虚构。
    # R28（2026-11-24 用户实报「贴文确认卡变纯文本」）：慢车道的语义是
    # 「重排已有行程」——无盘会话（clarify/intake 阶段）没有任何可重排的
    # 盘，贴入的完整行程文字是读点确认轮的输入，必须落主车道
    # （7089d612 在 _answer_clarification 的开卡挂点），不能被慢车道
    # 吸成后台重排任务后只剩一句纯文本回复。
    elif decision.lane is Lane.slow and session.plan is not None:
        # R20③ 异步重排基线：入队瞬间固化会话修订号。快车道用户操作会
        # 经 store.save 推进 rev；后台执行时若 rev 已前进，说明盘面被用户
        # 改过，旧快照的重排必须丢弃，不能覆盖用户最新手排状态。
        task = tasks.enqueue(
            "replan",
            {
                "session_id": session.session_id,
                "device_id": x_device_id,
                "text": request.text,
                "baseline_rev": session.rev,
            },
            device_id=x_device_id,
        )
        metrics.record(
            "slow",
            ttft_ms=(monotonic() - started) * 1000.0,
            intent=decision.intent,
            source=decision.source,
        )
        body = _plan_turn_body(
            session,
            L(
                "收到，重排已在后台进行，完成后会通知你（任务 "
                f"{task.task_id[:8]}…可稍后刷新查看）",
                "Got it — replanning in the background; you'll be notified"
                f" when done (task {task.task_id[:8]}…).",
            ),
            None,
        )
        body["lane"] = {
            "lane": "slow",
            "intent": decision.intent,
            "task_id": task.task_id,
        }
        return body

    try:
        session, reply, change = await agent.message(session, request.text)
    except PoiStoreUnavailableError:
        logger.warning("plan/message poi_store_unavailable")
        raise HTTPException(status_code=503, detail="poi_store_unavailable")
    except LLMError as exc:
        logger.exception("plan/message llm_error: %s", exc)
        raise HTTPException(status_code=502, detail="llm_error") from exc
    metrics.record(
        "main",
        ttft_ms=(monotonic() - started) * 1000.0,
        intent=decision.intent,
        source=decision.source,
    )
    # 2026-10-30 用户拍板「加入/减少 SITE，距离/步数重新从 API 算」：对话式
    # 增删改与按钮端点（pin/delete/move/retime）同款——变更后实测腿刷新
    # （缓存对零网络回放，新对走图商链，配额死降级估算不阻塞回合）。
    # 2026-11-13 快路径：落位已在 agent 内按直线估算标好腿，本回合不再整趟
    # 实测（图商惩罚/配额死时实测可拖 30s+）；动线实测交给下一次编辑/打开。
    fast_turn = consume_fast_turn(session.session_id)
    if session.plan is not None and not fast_turn:
        await agent.refresh_legs(session)
    _save_session(agent, store, session)
    body = _plan_turn_body(session, reply, change, alternatives=not fast_turn)
    body["lane"] = {"lane": "main", "intent": decision.intent}
    return body


# 无时刻卡下发过滤豁免类别（2026-11-13 拍板「未安排不显示」）：餐/酒店是
# 行程骨架（落地即吃/住），无时刻也随行程交付；交通 TransferItem 不在
# VisitItem 过滤范围内，天然豁免。内部清算层的 created/curated/tier≤3
# 保护名册只保「不删除」，不保「下发显示」——下发层一律滤掉。
_UNTIMED_KEEP_CATEGORIES = frozenset({"food", "hotel"})

#: R19: access-chain render cards -- kept like skeleton even
#: when untimed; demoting them to unplaced made the picked
#: shuttle card vanish from the timeline and polluted the
#: alternatives pool.
_LEG_RENDER_PREFIXES = (
    "leg-bridge-",
    "access-out-",
    "access-return-",
    "taxi-board-",
)


def _strip_untimed_items(plan):
    """API 出口过滤（2026-11-13 用户拍板「未安排（无时刻灰卡）不要显示」
    「只有替代项，不应该有未安排项」）：days[].items 中 start_time 为 None
    的非钉 VisitItem 从下发响应剔除，并转入 plan.unplaced——由
    attach_plan_alternatives 按正常备选规则亮成宿主卡「想去」chip
    （day_hint=原天号，选宿主同天优先）；pinned（铁律 19）与餐/酒店骨架
    保留。非变异——浅拷贝 plan/day 壳、条目对象共享，session.plan 本体与
    持久化会话不动（内部重排/清算逻辑不受影响）；assumptions 披露原样
    下发（披露是另一回事）。"""
    if plan is None:
        return plan
    days = []
    stripped: list[VisitItem] = []
    changed = False
    for day in plan.days:
        kept = []
        for item in day.items:
            if (
                isinstance(item, VisitItem)
                and item.start_time is None
                and not item.pinned
                and (item.category or "") not in _UNTIMED_KEEP_CATEGORIES
                and not str(item.item_id or "").startswith(_LEG_RENDER_PREFIXES)
            ):
                stripped.append(item)
                changed = True
            else:
                kept.append(item)
        if len(kept) != len(day.items):
            day = day.model_copy(update={"items": kept})
        days.append(day)
    if not changed:
        return plan
    unplaced = list(plan.unplaced or ())
    known_poi_ids = {c.poi_id for c in unplaced if c.poi_id}
    known_names = {str(c.name or "").strip().lower() for c in unplaced}
    for item in stripped:
        if (item.poi_id and item.poi_id in known_poi_ids) or (
            str(item.name or "").strip().lower() in known_names
        ):
            continue
        unplaced.append(
            UnplacedCandidate(
                name=item.name,
                name_en=item.name_en,
                poi_id=item.poi_id,
                category=item.category,
                tier=item.tier,
                duration_minutes=item.duration_minutes,
                location=item.location,
                city=item.city,
                day_hint=item.day,
                reason="untimed_demoted",
            )
        )
        if item.poi_id:
            known_poi_ids.add(item.poi_id)
        known_names.add(str(item.name or "").strip().lower())
    return plan.model_copy(update={"days": days, "unplaced": unplaced})


def _leg_origin_key(item):
    """R58b：腿端点坐标键（6 位小数）——实测回灌的坐标对匹配键。

    真坐标优先，锚定占位卡回退 anchor_location（与 legs._leg_point 同口径）。"""
    pt = getattr(item, "location", None) or getattr(item, "anchor_location", None)
    if pt is None:
        return None
    try:
        return (round(float(pt.lon), 6), round(float(pt.lat), 6))
    except (TypeError, ValueError, AttributeError):
        return None


#: 实测腿字段全集（R58b 快照/回灌口径——少一个字段都会让 wire 行缺角）
_R58_LEG_FIELDS = (
    "distance_to_next_km",
    "next_walk_minutes",
    "next_leg_mode",
    "next_leg_minutes",
    "next_leg_cost_cny",
    "next_leg_cost_note",
    "leg_source",
    "next_leg_detail",
)


def _measured_leg_snapshot(plan):
    """R58b：按「起点坐标, 终点坐标」对快照盘上的图商实测腿。

    读路径热修（必去让位/撤卡后的全量重算）与响应层自由餐卡填充都会
    annotate——直线估算把实测覆盖（用户实报：库里酒店→迪士尼已是
    34.5km/65 分/¥93 实测，wire 又回 20.18km/37 分/¥57 直线估算）。
    前向对取 leg_pairs 的端点；纯打车回城明细取（卡坐标, 城市锚点）。"""
    snap: dict = {}
    if plan is None:
        return snap
    from app.services.itinerary.legs import _day_city_anchor, leg_pairs

    days = list(getattr(plan, "days", ()) or ())
    anchors = {}
    for day in days:
        pt, _name = _day_city_anchor(day)
        anchors[id(day)] = pt
    for a, b, _km in leg_pairs(plan):
        src = getattr(a, "leg_source", None)
        if not src or src == "estimate":
            continue
        o, d_pt = _leg_origin_key(a), _leg_origin_key(b)
        if o is None or d_pt is None:
            continue
        snap[(o, d_pt)] = {f: getattr(a, f, None) for f in _R58_LEG_FIELDS}
    for day in days:
        anchor_pt = anchors.get(id(day))
        if anchor_pt is None:
            continue
        for it in getattr(day, "items", ()) or ():
            src = getattr(it, "leg_source", None)
            detail = getattr(it, "next_leg_detail", None)
            if not src or src == "estimate" or not isinstance(detail, dict):
                continue
            if detail.get("direction") != "return":
                continue
            o, d_pt = _leg_origin_key(it), _leg_origin_key(anchor_pt)
            if o is None or d_pt is None:
                continue
            snap[(o, d_pt)] = {f: getattr(it, f, None) for f in _R58_LEG_FIELDS}
    return snap


def _restore_measured_legs(plan, snap):
    """R58b：全量重算后按坐标对回灌实测腿字段。

    只回灌「被重算成估算」的腿，且起点+终点坐标对都没变——拓扑真的
    变了（填充换锚/挪卡撤卡）的腿保留重算值，绝不把 A 对端的实测明细
    错挂到 B 对端上。返回回灌条数。"""
    if plan is None or not snap:
        return 0
    import copy as _copy

    from app.services.itinerary.legs import _day_city_anchor, leg_pairs

    restored = 0
    days = list(getattr(plan, "days", ()) or ())
    for a, b, _km in leg_pairs(plan):
        # 2026-12-04 用户令：酒店缺失上限腿不回灌实测（起点=未知酒店，
        # 缓存对是城心假起点——回灌会顶掉「最多约 1 小时」口径）。
        if getattr(a, "next_leg_hotel_missing", False):
            continue
        src = getattr(a, "leg_source", None)
        if src and src != "estimate":
            continue
        fields = snap.get((_leg_origin_key(a), _leg_origin_key(b)))
        if not fields:
            continue
        for f, v in fields.items():
            if f == "next_leg_detail" and isinstance(v, dict):
                v = _copy.deepcopy(v)
            setattr(a, f, v)
        restored += 1
    for day in days:
        anchor_pt = _day_city_anchor(day)[0]
        if anchor_pt is None:
            continue
        for it in getattr(day, "items", ()) or ():
            detail = getattr(it, "next_leg_detail", None)
            if not (isinstance(detail, dict) and detail.get("direction") == "return"):
                continue
            src = getattr(it, "leg_source", None)
            if src and src != "estimate":
                continue
            fields = snap.get((_leg_origin_key(it), _leg_origin_key(anchor_pt)))
            if not fields:
                continue
            for f, v in fields.items():
                if f == "next_leg_detail" and isinstance(v, dict):
                    v = _copy.deepcopy(v)
                setattr(it, f, v)
            restored += 1
    return restored


def _sweep_orphan_render_cards(plan):
    """R93（2026-12-04 圆明园重复腿案）：下发副本清孤儿接驳卡——宿主站点
    已不在盘面（任何一天）的 access-out- / access-return- / taxi-board-
    卡（1520 会话实录：八达岭在站点确认时已删，Day1 仍挂 09:00「去程·
    前门发车中心→班车约110分」幽灵卡，腿链跨幽灵卡重算 → 同一段回程
    打车三处显示、交通时长重复计入）。copy-on-write：无孤儿时原对象透传，
    session.plan 本体不动。"""
    if plan is None:
        return plan
    from app.services.itinerary.pipeline import (
        _render_card_owner_id,
        drop_orphan_render_cards,
    )

    site_day = {
        i.item_id: d.day
        for d in plan.days
        for i in d.items
        if i.item_id and _render_card_owner_id(i.item_id) is None
    }
    if not any(
        (owner := _render_card_owner_id(i.item_id)) is not None
        and (owner not in site_day or site_day[owner] != d.day)
        for d in plan.days
        for i in d.items
    ):
        return plan
    out = plan.model_copy(deep=True)
    dropped = drop_orphan_render_cards(out)
    logger.info("plan: orphan render cards swept: %d", dropped)
    return out


def _with_gap_bridges(plan):
    """R12 响应件：>=45 分钟同日空档挂「前往下一站」交通桥卡（幂等、
    非变异链路下游再挂一次也安全）。展示糖——挂挂失守绝不挂挂挂挂
    坏行程。"""
    from app.services.trip_solver.assembly.bridges import (
        attach_gap_bridges,
    )

    try:
        return attach_gap_bridges(plan)
    except Exception:
        logger.warning("plan gap bridges attach failed", exc_info=True)
        return plan


def _dedupe_plan_assumptions(plan):
    """R19: content-dedupe the assumptions block (order-preserving,
    non-mutating). Heal passes re-emit notes on every gate and the
    plan/session double-write plus background replan races can
    stamp the same line twice (live 07:30 pick: 6 lines x 2).
    """
    if plan is None:
        return plan
    lines = list(getattr(plan, "assumptions", None) or [])
    seen = set()
    deduped = [a for a in lines if not (a in seen or seen.add(a))]
    if len(deduped) == len(lines):
        return plan
    return plan.model_copy(update={"assumptions": deduped})


def _anchor_nested_food_cards(plan) -> None:
    """把完全嵌在景点窗内的自由餐卡锚到宿主坐标（rule 1 同址豁免）。

    2026-12-05 it-665d00e2bea1 出站副本实录：长安十二时辰（主题街区）
    18:05-21:05 内嵌 19:05 晚饭，heal_free_meal_cards 只给了时刻没给锚点，
    validator 按「双订」报 rule 1。街区时间包含餐厅时间是既定口径
    （fusion_food_nested），出站副本补锚即可，不挪时刻、不拆嵌套。
    """
    for day in getattr(plan, "days", ()) or ():
        timed = [
            i
            for i in day.items
            if isinstance(i, VisitItem) and i.start_time and i.end_time
        ]
        hosts = [
            i
            for i in timed
            if (i.category or "") not in ("food", "hotel", "transfer", "transport")
            and i.location is not None
        ]
        for meal in timed:
            if (meal.category or "") != "food":
                continue
            fs = meal.start_time.hour * 60 + meal.start_time.minute
            fe = meal.end_time.hour * 60 + meal.end_time.minute
            if fe < fs:
                continue
            for host in hosts:
                hs = host.start_time.hour * 60 + host.start_time.minute
                he = host.end_time.hour * 60 + host.end_time.minute
                if hs <= fs and fe <= he:
                    meal.anchor_location = host.location.model_copy()
                    meal.anchor_from_prev = True
                    break


def _settle_response_timeline(plan) -> None:
    """出站副本时间线收口：消除非嵌套卡的时间重叠（rule 1）。

    只跑在响应副本上，兜住自由餐填充/回城卡/桥卡重挂后的时序漂移。钉住卡
    不动；同址嵌套餐（街区里的餐厅）不拆。引擎/会话本体不受影响。
    """
    from app.services.itinerary.solver import fusion_food_nested

    for day in getattr(plan, "days", ()) or ():
        for _ in range(20):
            timed = sorted(
                (
                    i
                    for i in day.items
                    if isinstance(i, VisitItem) and i.start_time and i.end_time
                ),
                key=lambda i: (
                    i.start_time.hour * 60 + i.start_time.minute,
                    i.end_time.hour * 60 + i.end_time.minute,
                ),
            )
            changed = False
            for prev, cur in zip(timed, timed[1:]):
                ps = prev.start_time.hour * 60 + prev.start_time.minute
                pe = prev.end_time.hour * 60 + prev.end_time.minute
                cs = cur.start_time.hour * 60 + cur.start_time.minute
                ce = cur.end_time.hour * 60 + cur.end_time.minute
                ce_eff = ce + 24 * 60 if ce < cs else ce
                if pe <= cs or cur.pinned:
                    continue
                if fusion_food_nested(prev, cur, (ps, pe), (cs, ce)):
                    continue
                dur = ce_eff - cs
                new_start = pe
                if new_start >= 24 * 60:
                    continue
                cur.start_time = time(new_start // 60, new_start % 60)
                new_end = new_start + dur
                cur.end_time = time((new_end // 60) % 24, new_end % 60)
                cur.duration_minutes = dur
                changed = True
                break
            if not changed:
                break


def _with_free_meal_fill(plan, session):
    """R41h-b：出站计划统一过一遍「自由餐卡 → 就近真餐厅」填充。

    只落在 **deepcopy 的出站副本** 上（R41e：就地改会话盘会与卡窗重绑/补卡
    自愈器互相搬卡，同一会话每次刷新的餐厅集合会漂）；失败原样返回、绝不
    挡出站。所有下发完整行程的出口（GET / start / turn）统一走本助手——
    只接消息回合会让 H5 刷新（GET）看到的盘没有推荐。
    """
    _resp_final = plan
    try:
        import copy as _copy
        from types import SimpleNamespace as _SN

        _resp = _copy.deepcopy(plan)
        # R39c：keep/both=引擎盘，读路径只换店不重排（引擎刻意排的嵌套/
        # 并窗形状不改）；legacy/引擎重解盘照旧按铁律 7 收口。
        _keep_seq = str(getattr(session, "sequence_choice", "") or "") in (
            "keep",
            "both",
        )
        heal_free_meal_cards(
            _SN(plan=_resp, session_id=getattr(session, "session_id", "?")),
            retime=not _keep_seq,
        )
        # 街区宿主窗内的自由餐卡补锚（rule 1 同址嵌套豁免），再收口时间线。
        _anchor_nested_food_cards(_resp)
        _settle_response_timeline(_resp)
        # 2026-12-05 用户实报 Day2「transportation leg time is not calculated
        # for next site start time」的存量面兜底：老版本 heal 把占位餐卡换成
        # 真店后已落库，出站不再经过 filled 分支——这里对出站副本统一再收口
        # 一次（与装配出口/GET 读闸同一个 enforce_travel_gaps，幂等），保证
        # 「交通腿时间计入下一站开幕」对已持久化的命名餐卡同样生效。
        if not _keep_seq:
            try:
                from app.services.trip_solver.assembly.materialize import (
                    enforce_travel_gaps as _enforce_gaps,
                )

                for _gn in _enforce_gaps(_resp):
                    if _gn not in _resp.assumptions:
                        _resp.assumptions.append(_gn)
            except Exception:  # noqa: BLE001 - 收口失败绝不能挡住出站
                logger.warning(
                    "plan: response travel-gap enforce failed", exc_info=True
                )
        # R58b：填充重算（heal 内全量 annotate）不得把实测腿打回直线估算。
        _restore_measured_legs(_resp, _measured_leg_snapshot(plan))
        _resp_final = _resp
    except Exception:  # noqa: BLE001 - 推荐失败绝不能挡住出站
        logger.warning("plan: free meal fill on response failed", exc_info=True)
        _resp_final = plan
    # R57c-final：board-day 打车段清零——出站副本交付前的最后一道（单点
    # 覆盖全部走本助手的出站口；实测回灌与 R41h-b 填充管线尾部 annotate
    # 都发生在上面，scrub 必须在其后）。
    from app.services.itinerary.legs import (
        _scrub_board_day_taxi_fields as _scrub_bdt,
    )

    try:
        _scrub_bdt(_resp_final)
    except Exception:
        logger.warning("plan: board-day taxi scrub failed", exc_info=True)
    # R66：回城投影对账——heal 尾部全量 annotate 会把 attach_return_cards
    # 清掉的景区卡回城腿行重算回魂（同一回程两行两个口径：链合计 vs 卡面，
    # 用户实报「回城60公里接驳142分钟」与「15:30回城98分钟」并存）；
    # fast_turn 不重投影时引擎落卡与腿行同屏同理。scrub 之后同点对账，
    # 全部出站口单点覆盖。
    from app.services.itinerary.legs import reconcile_return_projection

    try:
        reconcile_return_projection(_resp_final)
    except Exception:
        logger.warning("plan: return projection reconcile failed", exc_info=True)
    # 交付前最后一道物理闸（2026-12-07 上海 D8/D9 实报）：上面所有收口
    # 都跑在自由餐填充/桥卡重挂之前，出站盘仍可能带两件整日件同日重叠、
    # 真餐厅 0/15 分钟贴排。这里按校验器同一口径再收一次；修不动的移出
    # 并披露，保证 body["violations"] 看到的就是这份已收口的盘。
    # 空盘（legacy 营救等只给 ready 状态、尚无 plan 的会话）没有卡可收，
    # 且本助手奉行「绝不挡出站」——跳过并在异常时只记日志。
    if _resp_final is not None:
        try:
            from app.services.itinerary.closeout import close_out_response

            # 不再 deepcopy：成功路径 _resp_final 本就是出站副本；填充失败
            # 路径按 R64ob 契约必须保持「原样返回会话盘同一引用」，深拷会把
            # 身份换掉。收口与后面的 scrub/reconcile 一样就地修正。
            for _note in close_out_response(_resp_final):
                if _note not in _resp_final.assumptions:
                    _resp_final.assumptions.append(_note)
        except Exception:
            logger.warning("plan: response closeout failed", exc_info=True)
    # R12 桥卡必须在自由餐卡填充/顺延**之后**重挂（幂等先清后挂）：餐卡会
    # 占用/移动时间线，按旧形状算出的桥卡会与午晚餐厅卡重叠（it-665d00e2bea1
    # 出站副本实录：午餐 12:45-13:15 与同窗 leg-bridge 双卡）。重挂后桥卡
    # 永远只填最终形状的真空档。
    _settle_response_timeline(_resp_final)
    try:
        from app.services.trip_solver.assembly.bridges import attach_gap_bridges

        _resp_final = attach_gap_bridges(_resp_final)
    except Exception:
        logger.warning("plan: response gap bridges reattach failed", exc_info=True)
    # 观光日终闸（2026-12-09，交付口径）：响应副本收口结束后复核一次——
    # 自由餐填充后跑过的 enforce 顺延出站盘，最后补上这道 21:00 日终闸，
    # 交付的 plan/violations 与用户看到的卡永远同源同一份、不留 >21:00
    # 的观光假行程。这里是交付副本（没有营救窗口），排不下就明说让位。
    if _resp_final is not None:
        try:
            from app.services.itinerary.solver import enforce_sightseeing_day_end

            _resp_final.assumptions.extend(
                enforce_sightseeing_day_end(_resp_final, demote_musts=True)
            )
        except Exception:  # noqa: BLE001 - 收口失败绝不能挡住出站
            logger.warning("plan: response day-end gate failed", exc_info=True)
    return _resp_final


def delivered_violations(plan) -> list:
    """交付盘口径的校验结果（2026-12-09 Day8 实报）：`violations` 描述的对象
    必须是用户**实际看到**的那份盘。

    读口径（GET / from-itinerary / start）此前直接校验 `session.plan`（收口与
    自由餐推荐之前的底稿）：交付副本已被 `_with_free_meal_fill` 收口的贴排，
    刷新后仍会把旧错报回来；只在交付副本里补出来的真餐厅，其通勤腿错误又
    没人看见。统一改为校验 `body["plan"]`（与 `_plan_turn_body` 同款）。
    """
    if plan is None:
        return []
    return validate_plan(plan, poi_hours=[]).violations


def _plan_for_response(plan):
    """行程下发出口装配（2026-11-13 拍板「未安排卡不显示」）：先剔无时刻
    非钉参访卡（剔除件转 plan.unplaced，亮成宿主卡「想去」chip——只有
    替代项，没有未安排项），再把晨卡收成「出发时刻点」（2026-11-16 拍板
    「早晨卡只有出发时间，没有 DURATION」），最后挂同级备选 chip。所有
    返回完整行程的端点（start / from-itinerary / _plan_turn_body 一族）
    统一走本入口，禁止旁路。"""
    plan = _sweep_orphan_render_cards(plan)
    plan = _dedupe_plan_assumptions(plan)
    plan = _plan_with_alternatives(
        _morning_point_cards(_hotel_cards_front_back(_strip_untimed_items(plan)))
    )
    try:
        plan = attach_return_cards(plan)
    except Exception:  # 展示糖：绝不能把行程卡拉挂
        logger.warning("plan return cards attach failed", exc_info=True)
    # R14（2026-11-21 用户令「打车应该在酒店和去程之间」FIX）：引擎远郊日
    # 去程卡里的打车段拆成独立 🚕 卡插在晨卡与去程卡之间——响应副本渲染件
    # （幂等先清后挂；会话本体零打车卡），交通桥卡在最终形状上重挂。
    from app.services.itinerary.legs import attach_outbound_taxi_cards

    try:
        plan = attach_outbound_taxi_cards(plan)
    except Exception:  # 展示糖：绝不能把行程卡拉挂
        logger.warning("plan outbound taxi cards attach failed", exc_info=True)
    # R12（2026-11-19 拍板「天安门后应该在去下一个景点的路上，而不是
    # 空着等到午餐卡」）：>=45 分钟的同日空档挂可见「前往下一站」交通
    # 桥卡——与回城卡同契约（响应副本、幂等先清后挂），session 本体
    # 与持久会话零桥卡。
    from app.services.trip_solver.assembly.bridges import (
        attach_gap_bridges,
    )

    try:
        return attach_gap_bridges(plan)
    except Exception:  # 展示糖：绝不能把行程卡拉挂
        logger.warning("plan gap bridges attach failed", exc_info=True)
        return plan


def _hotel_cards_front_back(plan):
    """R13p（2026-11-21 用户拍板「酒店卡不应该出现在天安门后；酒店卡如果
    出现应该是第一位的」）：出站副本终态归位——晨卡（hotel-morning-）恒排
    当天最前、夜卡（hotel-night-）恒排最后，其余卡按开始时刻稳定重排。
    修两形状：①升旗锚缝尾 realign 只改时刻不动位次（天安门 07:10 曾显示
    在 day 中部、前面还是 09:30 的八达岭）；②旧快照里被误推到锚后的晨卡
    在此钳回首个非酒店卡之前（start = 首卡 start − 30，C-13 打包窗口径）。
    非变异：会话本体与持久快照不动（同 _morning_point_cards 契约）。

    2026-12-06 it-5f87bf5a8859 Day7（M50 00:13 越午夜溢出）：排序改走
    ``order_day_items`` 的跨午夜感知口径——凌晨溢出卡排到当天最后，不再被
    当成「首个非酒店卡」把晨卡钳成 00:00。只有首卡 ≥00:30 才钳（钳不出
    30 分钟窗口就保持原时刻，绝不下发 00:00）。"""
    if plan is None:
        return plan
    out = plan.model_copy(deep=True)
    for d in out.days:
        if not d.items:
            continue
        ordered = order_day_items(d.items)
        mornings = [
            i
            for i in ordered
            if isinstance(i, VisitItem)
            and (i.item_id or "").startswith("hotel-morning")
        ]
        others = [
            i
            for i in ordered
            if not (i.item_id or "").startswith(("hotel-morning", "hotel-night"))
        ]
        if mornings:
            first = next((i for i in others if i.start_time is not None), None)
            m = mornings[0]
            if first is not None and m.start_time is not None:
                m_min = m.start_time.hour * 60 + m.start_time.minute
                # 首卡按跨午夜口径取时间线分钟（凌晨溢出不会成为首卡）。
                f_min = day_timeline_key(first, d.items)[0]
                if m_min > f_min and f_min >= 30:
                    new_start = f_min - 30
                    dur = int(m.duration_minutes or 30)
                    m.start_time = time(new_start // 60 % 24, new_start % 60)
                    m.end_time = time(
                        (new_start + dur) // 60 % 24, (new_start + dur) % 60
                    )
        d.items = ordered
    return out


def _morning_point_cards(plan):
    """晨卡=出发时刻点（2026-11-16 用户拍板）：出站副本上把 hotel-morning
    卡的结束时间收成开始时间、时长归 0——「只有出发时间，没有 DURATION」。
    非变异：会话本体仍保留 30 分钟打包窗口（排期口径靠 start），只在
    下发副本上收。"""
    if plan is None:
        return plan
    mornings = [
        i
        for d in plan.days
        for i in d.items
        if isinstance(i, VisitItem) and (i.item_id or "").startswith("hotel-morning")
    ]
    if not mornings:
        return plan
    out = plan.model_copy(deep=True)
    for d in out.days:
        for i in d.items:
            if isinstance(i, VisitItem) and (i.item_id or "").startswith(
                "hotel-morning"
            ):
                i.end_time = i.start_time
                i.duration_minutes = 0
    return out


def _plan_with_alternatives(plan):
    """行程卡装配期挂「同级备选」（2026-11-05 拍板，规则见
    services/poi_alternatives）：深拷贝上挂，session.plan 本体与持久化
    会话永不携带展示数据。任何异常静默回落原 plan——备选是展示糖，
    绝不能把行程卡拉挂。"""
    try:
        return attach_plan_alternatives(plan, get_poi_detail_store())
    except Exception:
        logger.warning("plan alternatives attach failed", exc_info=True)
        return plan


def _resolve_must_poi_ids(
    must_names: list[str], cities: list[str] | None
) -> dict[str, str | None]:
    """点名必去 → POI 行键（2026-11-23 兵马俑案）。

    覆盖审计的名字匹配只认全等/双胞胎互含——别名必去（兵马俑 ↔
    秦始皇帝陵博物院）恒 miss：引擎明明把它排成了天卡，unarranged_musts
    横幅却报「必去未排上」、ensure_must_disclosure 还误补「未排入行程」。
    按引擎快照绑定同源（snapshot_from_request 的两步口径：
    candidate_by_name → match_text_names 兜底）解析行键；poi_id 命中
    已排卡即视为已排。解析失败/无库 → None（回落纯名匹配，行为与旧版
    一致）。纯内存查表，无 DB IO。
    """
    if not must_names:
        return {}
    try:
        store = get_poi_detail_store()
    except Exception:  # noqa: BLE001 - 键解析失败回落名匹配（审计不因库降级而炸）
        logger.warning("must poi-id resolve: store unavailable", exc_info=True)
        return {}
    out: dict[str, str | None] = {}
    for name in must_names:
        row = None
        for city in cities or []:
            row = store.candidate_by_name(city, name)
            if row:
                break
        if row is None:
            for city in cities or []:
                hits = store.match_text_names(city, name, limit=1)
                if hits:
                    row = hits[0]
                    break
        out[name] = str(row.get("id") or row.get("source_poi_id")) if row else None
    return out


def true_must_go_names(session) -> list[str]:
    """真必去名单（2026-12-13 用户纠正）：只有手动输入 / 手动链接导入
    的站点才是必去——即 ``must_visits`` 减去系统吸收的心愿行
    （``absorbed_wish_names``）。东方明珠广播电视塔是默认推荐被吸收
    成心愿后并进 must_visits 的，**不是必去**；上海中心大厦是手动
    输入的真必去（must_visits 首位、未被吸收）。名单只认来源，不认
    卡面 must 标记（吸收行卡面也带 must）。"""
    absorbed = {
        str(n or "").strip()
        for n in (getattr(session, "absorbed_wish_names", None) or [])
    }
    return [
        key
        for key in (
            str(n or "").strip() for n in (getattr(session, "must_visits", None) or [])
        )
        if key and key not in absorbed
    ]


def manual_priority_names(session) -> list[str]:
    """用户手排序（2026-12-13 拍板+纠正）：真必去（手动输入/手动链接）
    行序在先 → 吸收心愿行（must_visits 中其余部分）行序 → 确认名单
    余项（``confirmed_sites`` 是推荐生成序，不是手排序，故只作补漏，
    不作权威序——上海中心大厦在 confirmed 里排 #36、手动序里是 #1）。
    去重保序。装配容量闸/读闸删点按「填充 → 心愿 → 必去」分档、档内
    按此序倒序删，不得按 site_rank 把 #1 手选点挤掉。"""
    out: list[str] = []
    seen: set[str] = set()
    for src in (
        true_must_go_names(session),
        getattr(session, "must_visits", None) or [],
        getattr(session, "confirmed_sites", None) or [],
    ):
        for name in src:
            key = str(name or "").strip()
            if key and key not in seen:
                seen.add(key)
                out.append(key)
    return out


def manual_wish_names(session) -> list[str]:
    """心愿档名单：手排序中非真必去的部分（吸收心愿行 + 确认名单余项）。
    容量/营救让位时心愿档先于必去档被清（2026-12-13 用户令）。"""
    must_go = set(true_must_go_names(session))
    return [n for n in manual_priority_names(session) if n not in must_go]


def _audit_must_coverage(session: PlanSession) -> None:
    """必去覆盖审计（2026-11-17 豫园/外滩静默丢失案）：出站闸最后一道。

    每个 must_visit 在最终行程里必须 已排 / 落 unplaced / 有披露，三者皆无
    = 静默丢失——ensure_must_disclosure 自动补一条披露行，把「无声消失」
    机械变成「至少有披露」。只补文案不改排期（选点/求解器重构在途，那片
    不碰）；幂等，补过的行本身就是披露。
    """
    if session.plan is None:
        return
    # 2026-11-17 事故热修（会话 24379abd）：必去优先三闸 + 灰卡降级。
    lang = getattr(session, "lang", "zh") or "zh"
    must_names = getattr(session, "must_visits", None) or []
    # 2026-11-23 兵马俑案：别名必去键解析（见 _resolve_must_poi_ids）——
    # 兵马俑已被引擎排为「秦始皇帝陵博物院」卡，纯名匹配恒报「未排上」。
    must_poi_ids = _resolve_must_poi_ids(must_names, getattr(session, "cities", None))
    # 2026-12-13 慕田峪落单案（会话 8ce9ed1f）：远郊必去落单先按班次回座——
    # 无时刻的远郊必去卡、或落 unplaced 而当天班车去程卡还在（孤儿签名）
    # 时，最高优先级的必去不得被落单餐厅/低优先卡挤掉，其后卡顺延。存量
    # 会话打开即自愈；幂等（远郊点带时刻在场即零动作）。必须排在其余
    # 让位/清场 pass 之前——后面的闸都按「谁在场带时刻」判。
    notes: list[str] = reseat_stranded_remote_musts(
        session.plan,
        must_names=must_names,
        avoid_names=list(getattr(session, "avoid_sites", None) or []),
        lang=lang,
    )
    # R12-E（2026-11-19 用户令「指定的天坛为什么漏了，没指定的景山
    # 插进去了」）：先营救——被入场闸剥掉的必去顶进让出的填充窗口；
    # 营救不了再走必让位清场。
    # 分档让位（2026-12-13 用户纠正）：东方明珠是吸收心愿不是必去，
    # 真必去=must_visits 减吸收行；营救先清已点名心愿/默认本体卡，
    # 再动同档靠后的卡（上海中心大厦手动输入 #1 > 东方明珠默认）。
    notes += rescue_entry_gated_musts(
        session.plan,
        must_names=must_names,
        lang=lang,
        priority_order=manual_priority_names(session) or None,
        must_go_names=true_must_go_names(session),
    )
    # 让位清单（2026-11-22 上海→西安→北京案，用户「兵马俑 PRIORITY 最高，
    # 再怎么删也不会删它」）：让位不是撤完就算——撤不成就得放回，否则 D2
    # 只剩华清宫、下午空 5 小时，兵马俑/秦俑情凭空消失。
    evicted: list[tuple[int, int, object]] = []
    yield_notes = evict_fillers_when_must_unseated(
        session.plan, must_names=must_names, lang=lang, evicted=evicted
    )
    notes += evict_pre_remote_fillers(session.plan, lang=lang)
    notes += retime_remote_day_from_access(session.plan, lang=lang)
    # R12-C（2026-11-19 拍板「餐厅放午餐/晚餐卡上」）：存量/回退计划
    # 里观光卡形态的餐馆折进餐卡——读闸自愈，刷新即正。
    notes += fold_restaurant_visit_cards(session.plan, lang=lang)
    # R-3（2026-12-04 用户拍板「按点名顺序降级，点名卡 > MUST VISIT」）：
    # 降级产物按 must_visits 原始点名序落 unplaced，先点名的先落想去。
    untimed = demote_untimed_musts(
        session.plan,
        lang=lang,
        must_order=manual_priority_names(session) or must_names,
    )
    if evicted:
        # 读闸不做重解行程（2026-11-22 复核）：让位腾出的窗口只交给
        # rescue_entry_gated_musts 那条带入场闸/邻卡约束的安全通道（它在
        # 本闸最前面跑）；它没坐上的必去，任何「硬塞」都只会造出闭馆日
        # 的故宫 16:00-20:00、到达日 14:30-19:30 的颐和园这种假排期。
        # 所以这里只认「没坐上就把撤掉的放回」，宁可必去落想去。
        back: list = []
        notes += restore_evicted_fillers(
            session.plan, evicted, lang=lang, restored_out=back
        )
        # 放回的件不再说「已让位移出」——两句互相打架的文案只留真相那句；
        # 被别的口径（远郊日清场）挡住没放回的，移出文案照旧成立。
        back_names = {f"「{getattr(i, 'name', '')}」" for i in back}
        notes += [
            line for line in yield_notes if not any(name in line for name in back_names)
        ]
    if notes or untimed:
        # 热修动了盘面（撤补点/挪卡/降级灰卡）→ 腿字段按新布局重算：
        # annotate 只在生成期跑过，读闸改形后卡面还挂着撤掉的前补点腿、
        # 去程接驳链整段消失（2026-11-17 慕田峪复验实录：天安门卡挂着
        # 已被移出的老舍茶馆打车腿，09:30 专线无卡可挂）。幂等，重算
        # 只覆写展示腿字段。
        # R58b：重算不得把图商实测腿打回直线估算——先快照后按坐标对回灌。
        _measured_before = _measured_leg_snapshot(session.plan)
        annotate_legs(session.plan)
        _restore_measured_legs(session.plan, _measured_before)
    # 让位→回座→放回是一条会「来回试探」的链：同一个盘面每次过闸都会重算
    # 一遍，文案必须按内容去重（2026-11-22），否则刷新几次假设区就刷出一串
    # 重复的「已让位移出/已放回原时段」。幂等只指盘面，文案这里单独收口。
    seen = set(session.plan.assumptions)
    for line in notes:
        if line in seen:
            continue
        seen.add(line)
        session.plan.assumptions.append(line)
    # 已按「闭馆」单独披露过的必去，不再补一条「当天排不下」（2026-11-22
    # 故宫案：周一闭馆 × 暂未排上时刻 两句互相打架，用户看不出到底为什么）。
    closed_mentioned: set[str] = set()
    for line in session.plan.assumptions:
        if "闭馆" in line:
            match = re.search(r"「(.+?)」", line)
            if match:
                closed_mentioned.add(match.group(1))
    for line in untimed:
        logger.warning(
            "plan/session %s untimed must demoted: %s",
            session.session_id,
            line,
        )
        match = re.search(r"「(.+?)」", line)
        if match and match.group(1) in closed_mentioned:
            continue
        if line not in seen:
            seen.add(line)
            session.plan.assumptions.append(line)
    for line in ensure_must_disclosure(
        session.plan,
        getattr(session, "must_visits", None) or [],
        disclosed=session.assumptions or [],
        lang=lang,
        must_poi_ids=must_poi_ids,
    ):
        logger.warning(
            "plan/session %s must-visit silent drop: %s", session.session_id, line
        )
    # 双在场清脏（2026-11-17 基线排查实锤）：已排卡的必去不得同时挂在
    # unplaced——保守同体判定（poi_id 相同/规范名全等），互含不算
    # （外滩 vs 外滩源是两个景点，误清会丢合法 chip）。无披露必要：
    # 站点已在行程里，chip 本身是脏数据，记日志即可。
    dups = dedupe_unplaced_against_scheduled(session.plan)
    if dups:
        logger.warning(
            "plan/session %s unplaced duplicate chips removed: %s",
            session.session_id,
            [d.name for d in dups],
        )
    # 未排上必去名册（2026-11-17 一日游案）：H5 非折叠横幅的数据面——
    # 假设块折叠着用户不看，「必去未排上」必须一眼可见（想去 chip 只是
    # 次要面，无宿主卡时连 chip 都没有）。每次过闸重算，编辑后自愈。
    session.plan.unarranged_musts = unarranged_must_visits(
        session.plan, must_names, must_poi_ids=must_poi_ids
    )
    # R-2 超容量主动建议（2026-12-04 用户拍板）：必去物理上排不下时，
    # 不只把卡塞进 unplaced 让用户猜——主动给「加天数 / 精简必去」的解法。
    # 走既有 assumptions 披露通道（H5 的 unarranged_musts 横幅照常弹），
    # 按内容去重幂等，重开/刷新不重复刷行。
    advice = overcapacity_advice(
        session.plan.unarranged_musts,
        must_names,
        len(session.plan.days or []),
        lang=lang,
    )
    if advice and advice not in session.plan.assumptions:
        logger.warning(
            "plan/session %s over-capacity advice: %s", session.session_id, advice
        )
        session.plan.assumptions.append(advice)


def _r87_close_out(session) -> list[str]:
    """R87 级联收口（腿间隔自愈 → 腿窗让位 → 铁律 7 顺延）。

    2026-12-05（it-fc76fdeb4b1c 实报 Day3/Day7 铁律 7）：此前这段只在
    `_plan_turn_body` **装配完响应之后**跑，而 `_save_session` 又在其之前
    落库——交付体与库内盘面都停在收口前的脏状态（日志明确有 travel-gap
    enforce，但返回的 plan/violations 与库里都还是 0 分钟贴排）。现在落库
    前（`_save_session`）与响应装配前（`_plan_turn_body`）共用同一入口。
    幂等：间隔已合法即零动作、零备注。
    """
    if session.plan is None:
        return []
    from app.services.trip_solver.assembly.materialize import (
        enforce_travel_gaps,
        reseat_cards_inside_transfer_window,
    )

    notes: list[str] = []
    for note in reseat_cards_inside_transfer_window(session.plan):
        logger.warning(
            "plan/session %s xfer-window reseat (turn delivery): %s",
            session.session_id,
            note,
        )
        notes.append(note)
    # 先做「最小前推」的 enforce（钉/场次锚不动、只推后不重排），再做
    # heal_leg_gaps 的 legacy 兜底（清空重排会从当天晨间重铺，0 分钟贴排
    # 若先交给它，M50 会被重排到 08:30）。enforce 修净后 heal 幂等空转；
    # enforce 修不动（钉卡冲突/整日回滚）时 heal 才补位。
    for note in enforce_travel_gaps(
        session.plan,
        manual_priority_names(session) or None,
        manual_wish_names(session) or None,
    ):
        logger.warning(
            "plan/session %s travel-gap enforce (turn delivery): %s",
            session.session_id,
            note,
        )
        notes.append(note)
    for note in heal_leg_gaps(session.plan):
        logger.warning(
            "plan/session %s leg-gap heal (turn delivery): %s",
            session.session_id,
            note,
        )
        notes.append(note)
    # 观光出站三闸（2026-12-09）：收口阶段补的 enforce/heal 可能把观光卡
    # 顺延过入场闸或 21:00 日终，而此处此前完全不复检——库里与交付体都
    # 停在闸前（会话 it-5fb55be2345c Day7 田子坊 22:43-00:13、外滩
    # 00:43-02:05 实录）。三闸与读闸同源、幂等：
    #   1) 越午夜清闸：00:xx 回绕 / 23:59 钳制假条目直接移出；
    #   2) 入场闸：16:30/15:30 后开场的日间观光，必去清时刻交 audit 营救；
    #   3) 日终闸：21:00 后仍在当天内的晚场观光，同理收口。
    from app.services.agent.plan import (
        _evict_past_day_end_sights,
        _evict_past_midnight_sights,
        enforce_entry_gate,
    )

    for gate in (
        _evict_past_midnight_sights,
        enforce_entry_gate,
        _evict_past_day_end_sights,
    ):
        for note in gate(session.plan):
            logger.warning(
                "plan/session %s sight gate (%s): %s",
                session.session_id,
                gate.__name__,
                note,
            )
            notes.append(note)
    if notes:
        assumptions = list(getattr(session.plan, "assumptions", None) or [])
        for note in notes:
            if note not in assumptions:
                assumptions.append(note)
        session.plan.assumptions = assumptions
    # 闸后必去营救/披露：清掉时刻的必去必须顶回白天窗，营救不了才诚实
    # 落 unplaced——保存路径也要跑到，否则落库的盘面会留下无时刻必去。
    _audit_must_coverage(session)
    return notes


def _save_session(
    agent: PlanningAgent, store: PlanSessionStore, session: PlanSession
) -> None:
    """落库前的一致性钩子 + 落库（2026-11-29 景点清单确认轮）：会话开局带了
    confirm_sites 时，首版行程第一次以「可出图」状态落库前先开清单确认轮；
    轮已开着则让清单对齐当前行程。确认态必须随会话一起持久化，所以开轮在
    save 之前。开轮失败不拦落库（退化为直接出图）。

    2026-12-05：落库前先跑 R87 收口——修复「收口只在响应装配后跑、库里
    永远停在收口前」的交付/持久化错位（见 `_r87_close_out`）。"""
    opener = getattr(agent, "open_site_list_confirm", None)
    if opener is not None:
        try:
            opener(session)
        except Exception:
            logger.warning("plan: site-list confirm open failed", exc_info=True)
    _resync_engine_shuttle_timetable(session)
    _r87_close_out(session)
    store.save(session)


def _site_list_round_open(session) -> bool:
    """景点清单确认轮是否开着（state=site_confirm 且来源=plan）。"""
    return session.state == "site_confirm" and (
        (getattr(session, "pending_sites_source", "") or "") == "plan"
    )


def _site_status_gate(session, names: list[str]) -> list[str]:
    """确认卡 proposal 前 status 闸：库里明确下线/退役的名字不进卡。

    2026-12-05 用户令「we should hv status gate」。口径：
    - 只按「城市 + 精确名/别名」判下线，不做包含匹配——同城 active 的
      「北外滩国客中心」不能被 inactive 的「…沙滩嘉年华」带下去。
    - 库里查不到 / 有 active 同名行 / store 不可达时都保留（用户自建点与
      故障降级不误杀）；只静默剔除，不改写会话结构。
    - 2026-12-07：下线名集按城预取并缓存（全库下线名查询 ~20–70ms，按名
      重查会让整卡多出秒级开销）；``nonactive_names(city)`` 已按「全库
      下线 − 本城 active 孪生」口径覆盖省级 city 的下线行。
    """
    names = [n for n in names if n]
    if not names:
        return []
    try:
        store = get_poi_detail_store()
        city_of = getattr(session, "site_cities", None) or {}
        default_cities = [
            _canonical_city(c) for c in (getattr(session, "cities", None) or []) if c
        ]
        default_city = default_cities[0] if len(default_cities) == 1 else ""
        retired_cache: dict[str, set[str]] = {}

        def retired_for(city: str) -> set[str]:
            key = city or ""
            if key not in retired_cache:
                retired_cache[key] = {
                    _norm_site_name(x)
                    for x in (store.nonactive_names(key) or set())
                    if x
                }
            return retired_cache[key]

        kept: set[str] = set()
        for name in names:
            city = _canonical_city(city_of.get(name)) or default_city
            if not _name_is_offline_in(store, city, name, retired_for(city)):
                kept.add(name)
            else:
                logger.info("plan: site status gate dropped %s / %s", city or "*", name)
        return [n for n in names if n in kept]
    except Exception:
        logger.warning(
            "plan: site status gate unavailable; keeping names", exc_info=True
        )
        return names


def _name_is_offline_in(store, city: str, name: str, retired: set[str]) -> bool:
    """名字是否在库里明确下线——retired 为调用方按城预取并归一的名集。

    口径：
    - 城市已知时按「城市 + 精确名/别名」判，不做包含匹配；
    - 城市未知（多城会话里没标城）时用全库名集（``nonactive_names("")``）；
    - 库里查不到 / 有 active 同名行 / store 出错时都不算下线（不误杀
      用户自建点与故障降级）。
    """
    if not name:
        return False
    n = _norm_site_name(name)
    if not n:
        return False
    if n not in retired:
        return False
    try:
        alive = store.candidate_by_name(city, name)
    except Exception:
        alive = None
    # 同名 active 行（多源行复活 / active 孪生）胜过下线孪生，不误杀。
    return alive is None


def _name_is_offline(store, city: str, name: str) -> bool:
    """单名复查（保留给既有调用/测试）：按城取一次下线名集再判。

    批量路径（``_site_status_gate``）走 ``_name_is_offline_in`` 预取缓存，
    避免每个名字都重查全库。"""
    if not name:
        return False
    try:
        retired = {
            _norm_site_name(x)
            for x in (store.nonactive_names(city or "") or set())
            if x
        }
    except Exception:
        return False
    return _name_is_offline_in(store, city, name, retired)


def _site_card_names(session) -> list[str]:
    """确认卡上的全部地名：待确认清单 + 「未纳入」备选 + 心愿单面（英文名/
    城市/类别映射同样覆盖备选与心愿）。status 闸在出卡前统一过一遍。"""
    return _site_status_gate(
        session,
        [
            *session.pending_sites,
            *(
                name
                for names in (
                    getattr(session, "pending_site_wishes", None) or {}
                ).values()
                for name in names
            ),
            *(
                name
                for names in (
                    getattr(session, "pending_site_alts", None) or {}
                ).values()
                for name in names
            ),
        ],
    )


def _site_groups_payload(session) -> list[dict]:
    """景点清单确认轮的按城市分组载荷：已排景点（行程序）+ 用户点名要的
    （必去/自建）+ 心愿单面 + 每城「未纳入」备选；城市顺序 = 在行程中首次
    出现的顺序。取值优先级（2026-12-04 用户令）：手填/对话点名 > 心愿单 >
    已排 > 备选——wants 与 sites 分开，卡面才能按同一优先级排版。

    2026-12-04 二令「对话框和点名卡手填 > 心愿单」：心愿行开局被
    _absorb_wishlist 并进 must_visits 强钉，但来源已记在
    absorbed_wish_names——这些点归心愿单行，不占对话框点名的顶排。"""
    from app.services.agent.plan import _same_site

    named = [
        *(getattr(session, "must_visits", None) or []),
        *(getattr(session, "created_sites", None) or []),
    ]
    absorbed = list(getattr(session, "absorbed_wish_names", None) or [])

    def _by_user(name: str) -> bool:
        return any(_same_site(name, n) for n in named)

    def _from_wishlist(name: str) -> bool:
        return any(_same_site(name, w) for w in absorbed)

    # 备选/心愿键同样归一——存量会话/旧写入的键可能带「市」尾，按规范键对上
    alts: dict[str, list[str]] = {}
    for key, names in (getattr(session, "pending_site_alts", None) or {}).items():
        alts.setdefault(_canonical_city(key), []).extend(names)
    wishes: dict[str, list[str]] = {}
    for key, names in (getattr(session, "pending_site_wishes", None) or {}).items():
        wishes.setdefault(_canonical_city(key), []).extend(names)
    # 卡面四面共用同一道 status 闸：inactive 的名字一律不 proposal（含旧会话
    # 快照、用户点名/心愿/备选各面），active 同名与库外自建点照常保留。
    allowed = set(
        _site_status_gate(
            session,
            [
                *session.pending_sites,
                *[n for names in wishes.values() for n in names],
                *[n for names in alts.values() for n in names],
            ],
        )
    )
    alts = {k: [n for n in v if n in allowed] for k, v in alts.items()}
    wishes = {k: [n for n in v if n in allowed] for k, v in wishes.items()}
    groups: dict[str, list[str]] = {}
    for name in session.pending_sites:
        if name not in allowed:
            continue
        city = _canonical_city((getattr(session, "site_cities", None) or {}).get(name))
        groups.setdefault(city, []).append(name)
    out: list[dict] = []
    for city, names in groups.items():
        # 心愿面与已排面互斥：清单轮开着时用户加了点、sync 重写清单后，
        # 已排进本城的点不再重复出现在心愿行（同一 chip 两处会重复计数）。
        # 但被吸收成必去的心愿行例外——它们本来就该在心愿行（低对话框点名
        # 一档），从顶排 wants 挪过来。
        _w = [
            w
            for w in (wishes.get(city) or [])
            if not any(_same_site(w, n) for n in names)
        ]
        _w += [
            n
            for n in names
            if _from_wishlist(n) and not any(_same_site(n, w) for w in _w)
        ]
        _want = [n for n in names if _by_user(n) and not _from_wishlist(n)]

        def _in_wish(n):
            return any(_same_site(n, w) for w in _w)

        out.append(
            {
                "city": city,
                "wants": _want,
                "sites": [n for n in names if n not in _want and not _in_wish(n)],
                "wishes": _w,
                "alts": list(alts.get(city) or []),
            }
        )
    return out


def _site_capacity_payload(session) -> dict[str, int]:
    """每城本次可排景点位数 = 该城活动天数 × 4。

    单一口径来自 PlanningAgent._site_capacity_by_city，卡片计数与后端扣减
    不能再各算各的（2026-12-06 上海 3 天卡面出 15 个的根因之一）。
    """
    try:
        return PlanningAgent._site_capacity_by_city(session)
    except Exception:
        logger.warning("plan: site capacity payload failed", exc_info=True)
        return {}


def _site_names_en_payload(session) -> dict[str, str]:
    """确认卡站点英文名（2026-11-25「选英文时站点还是中文」）。

    chips/句子由前端与问句层按 UI 语言消费；zh 请求直接空表零开销。
    现场解析不落会话结构——旧会话（无档案）同样获得英文名显示。
    """
    names = [n for n in _site_card_names(session) if n]
    if not names or get_lang() == "zh":
        return {}
    try:
        return get_poi_detail_store().display_names_en(names) or {}
    except Exception:
        logger.warning("plan: site_names_en payload lookup failed", exc_info=True)
        return {}


def _plan_turn_body(
    session, reply: str, change, *, alternatives: bool = True, _r87_guard: bool = True
) -> dict:
    """Shared response envelope for message + sites/confirm turns."""
    if _site_list_round_open(session) and session.history:
        _q = (
            session.history[-1].content
            if session.history[-1].role == "assistant"
            else ""
        )
        reply = _q if not reply or reply == _q else reply + "\n" + _q
    body: dict = {
        "reply": reply,
        "state": session.state,
        # 2026-11-13：换局（新行程）时后端返回的是**另一个**会话，前端要
        # 跟着换指针，否则保存/导出仍挂在上一趟行程上。同会话回合原样。
        "session_id": session.session_id,
    }
    if session.state == "site_confirm":
        gated_sites = _site_status_gate(session, session.pending_sites)
        body["sites"] = gated_sites
        body["sites_source"] = session.pending_sites_source
        body["site_cities"] = {
            n: _canonical_city((getattr(session, "site_cities", None) or {}).get(n, ""))
            for n in _site_card_names(session)
        }
        body["site_kinds"] = {
            n: (getattr(session, "site_kinds", None) or {}).get(n, "sight")
            for n in _site_card_names(session)
        }
        body["site_names_en"] = _site_names_en_payload(session)
        # 每城上限始终随卡呈现，供前端计数/超出提示（2026-12-03 超选口径统一）
        body["site_capacity"] = _site_capacity_payload(session)
        if session.pending_sites_source == "plan":
            body["site_groups"] = _site_groups_payload(session)
        # R25：文字日程（site_days 非空）→ 同一张卡上问顺序选边
        _sd = {
            str(n): int(d)
            for n, d in (getattr(session, "site_days", None) or {}).items()
            if str(n) in set(gated_sites) and isinstance(d, int) and d > 0
        }
        if _sd:
            body["sequence_ask"] = {
                "days": _sd,
                "options": ["keep", "replan", "both"],
            }
    # R25d：both 选边后的引擎自排版会话号（H5 据此渲染「查看引擎版」）
    if getattr(session, "alt_session_id", None):
        body["alt_session_id"] = session.alt_session_id
        body["alt_role"] = getattr(session, "alt_role", None) or "primary"
    if session.state == "resto_confirm":
        body["restos"] = [r.model_dump() for r in session.pending_restos]
    if session.state == "clarify":
        body["clarify"] = clarify_questions(session)
    if session.plan is not None and not _site_list_round_open(session):
        # 景点清单确认轮开着时不带行程：先确认清单再出图。
        # 出站前条目 id 重号自愈（2026-11-13 磁器口换点 422）：新增条目可能
        # 撞上会话里载入的旧号，前端拿到重号卡片后按 id 换点会命中别天那条。
        heal_item_ids(session)
        # 餐卡=槽位、餐厅=数据：旧会话漂在卡窗外的餐厅在出站前回填
        heal_meal_cards(session)
        # R38b：旧会话午/晚餐卡被酒廊/大堂吧占着（R38 前生成）→ 按评分+
        # 就近换真餐馆，刷新即修（幂等，库里没有达标店就不动）。
        heal_non_meal_meal_cards(session)
        # 到达日不再整天没安排（2026-11-13 六拍）：旧行程的空到达日出站前
        # 补一段「城市漫步（自由安排）」+ 缺的餐卡，刷新即修不必重规划。
        # R39c：keep/both=引擎盘，只补缺卡、不做重叠顺延（见 _ensure_meal_cards）。
        _keep_seq = str(getattr(session, "sequence_choice", "") or "") in (
            "keep",
            "both",
        )
        heal_arrival_light(session.plan, reconcile=not _keep_seq)
        # 餐卡与紧邻景点的通勤腿（2026-11-15）：出站最后一道对账。
        # 餐卡重排（装配/编辑/救急）都可能在收口后抹平间隙，这里在真正
        # 交付的 plan 上补回；幂等——无间隙时不产生备注、不改时刻。
        # R39c：keep/both（引擎盘）跳过——会顺延景点给餐卡腾通勤；legacy 照旧。
        if not _keep_seq:
            session.plan.assumptions.extend(_open_meal_leg_gaps(session.plan))
        # R13o③：升旗锚在消息回合出站前同样收口（引擎 replan/edit 的新
        # 计划此前不带旗时）——幂等，先于入场闸跑。
        from app.services.agent.plan import _apply_flag_schedule

        _apply_flag_schedule(session.plan)
        # 白天入场闸读闸（2026-11-17 二拍）：顺延/贴锚/兜底把非钉普通观光
        # 卡推过 16:00/15:30 开场带的，出站前退回无时刻并披露（幂等）。
        session.plan.assumptions.extend(enforce_entry_gate(session.plan))
        # R39d：上面的 heal 可能补出午/晚餐卡（引擎盘缺卡时），补卡发生在
        # refresh_legs 的 annotate 之后——这里补算一次腿（幂等、零网络），
        # 新卡才有来路/去路腿（颐和园→午饭 实报）。
        from app.services.itinerary.legs import annotate_legs

        # only_missing：refresh_legs 的高德实测腿原样保留，只补新卡/缺腿卡。
        annotate_legs(session.plan, only_missing=True)
        # 必去覆盖审计（2026-11-17）：出站闸最后一道——必去无声消失自动补披露。
        _audit_must_coverage(session)
        # 站点地址/营业时间读路径兜底（2026-12-04）：旧会话/legacy 路径生成
        # 时可能未带 address，GET 打开前从 poi 库补齐，防卡面「无地址」。
        # 只填空、不覆盖；store 缺失时静默跳过，绝不拖死 GET。
        # 2026-12-04 500 事故：本函数没有 agent 形参（二十多个出站口共用），
        # 原实现引用未定义名 agent / session_id，且 import 写在 try 外——
        # NameError 直接把 GET /plan 与 sites/confirm 打成 http_500（确认卡
        # 明明已落盘却回失败）。store 走进程级单例（与 api 层 441/488 行同源），
        # import 也收进 try：显示糖绝不允许挡交付。
        try:
            from app.services.trip_solver.live import _fill_detail_from_store

            _fill_detail_from_store(session.plan, get_poi_detail_store())
        except Exception:  # noqa: BLE001 - 显示糖，失败不挡交付
            logger.warning(
                "plan/get %s address backfill failed",
                session.session_id,
                exc_info=True,
            )
        # R87 级联收口（GET /plan/{id} 同款出站闸）：必须在 `_resp_plan`
        # 装配之前跑——收口会改 `session.plan` 的时刻，晚于副本装配则交付体
        # 仍是收口前的脏盘（2026-12-05 it-fc76fdeb4b1c Day7 实锤：库里与
        # 返回体都还是 16:30 贴排，日志却有 travel-gap enforce）。幂等。
        if _r87_guard:
            _r87_close_out(session)
            # 收口三闸可能清掉必去时刻——audit 必须在其后重跑，才能把
            # 必去顶回白天窗或诚实落 unplaced（2026-12-09）。
            _audit_must_coverage(session)
        # 2026-11-13 快路径：备选 chip 装配是整池扫描（18 件 ~4.5s），
        # 加心愿回合先跳过——卡片本体完整，备选在下次普通回合/打开行程补回。
        _resp_plan = (
            _plan_for_response(session.plan)
            if alternatives
            else _with_gap_bridges(
                _strip_untimed_items(_sweep_orphan_render_cards(session.plan))
            )
        )
        # R41e/R41h-b + R57c-final：自由餐卡就近推荐与 board-day 打车段
        # 清零（scrub 收在 _with_free_meal_fill 内、出站副本交付前）——
        # 所有出站口单点覆盖，fast_turn（alternatives=False）同样生效。
        body["plan"] = _with_free_meal_fill(_resp_plan, session)
        # 校验口径 = 用户实际看到的出站盘（含自由餐推荐/桥卡重挂后的最终
        # 形状），不再只校验 session.plan：旧口径会漏掉出站副本里餐卡/桥卡
        # 的重叠，也会把只在内存里临时补卡的 session 报错带出去
        # （it-665d00e2bea1：正文有 food-dinner-ph-d6 重叠，库里却没有这张卡）。
        body["violations"] = delivered_violations(body["plan"])
    if change is not None:
        body["change"] = change
    return body


@router.post("/plan/{session_id}/sites/confirm")
async def confirm_plan_sites(
    session_id: str,
    request: PlanSitesConfirmRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """H5 点选「必去」确认（product rule 2026-10-20）：the picked names
    ride straight to the wishlist write + pipeline — no composed text
    to re-parse; unpicked candidates are never recorded."""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.state != "site_confirm" or not session.pending_sites:
        raise HTTPException(status_code=409, detail="not_awaiting_sites")
    # R25d both：主盘按 keep（写明顺序）生成，另产一份引擎自排版。
    _seq_raw = str(request.sequence or "").strip().lower()
    _both = _seq_raw == "both"
    _primary_seq = "keep" if _both else (request.sequence or None)
    try:
        session, reply, change = await agent.confirm_sites(
            session, request.mandatory, _primary_seq, extra=request.extra or None
        )
    except PoiStoreUnavailableError:
        logger.warning("plan/sites_confirm poi_store_unavailable")
        raise HTTPException(status_code=503, detail="poi_store_unavailable")
    except LLMError as exc:
        logger.exception("plan/sites_confirm llm_error: %s", exc)
        raise HTTPException(status_code=502, detail="llm_error") from exc
    if _both:
        try:
            _alt = await _make_alt_engine_plan(agent, session, store)
            if _alt is not None:
                session.alt_session_id = _alt.session_id
        except Exception:
            logger.warning("plan/sites_confirm alt-plan failed", exc_info=True)
    _save_session(agent, store, session)
    # 2026-12-05 用户令「GENERATE PLANNING 超过 2 分钟，improve」：确认后
    # 首版生成是延迟最敏感的一屏——同级备选 chip 是整池扫描的展示糖
    # （40 件计划实测 13s 纯 CPU），先跳过；卡片本体完整，用户下次打开
    # 行程/下一轮对话由 GET 或 message 的 _plan_turn_body 默认装配补回。
    return _plan_turn_body(session, reply, change, alternatives=False)


@router.post("/plan/{session_id}/images")
async def plan_session_images(
    session_id: str,
    files: list[UploadFile] = File(...),
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """📷 图片读点（2026-11-14 用户拍板「图片上有的也抽出来」）。

    图片（笔记截图/行程照片/地图）读出的地点与链接、文字同一条确认轮：
    用户点选的才写进行程中心心愿单并排期，未点选的不入库。"""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    images: list[tuple[bytes, str]] = []
    for upload in list(files)[:_MAX_START_IMAGES]:
        mime = (upload.content_type or "").lower()
        if mime and mime not in _ALLOWED_IMAGE_MIME:
            raise HTTPException(status_code=422, detail="unsupported_image_type")
        data = await upload.read()
        if len(data) > _MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="image_too_large")
        if data:
            images.append((data, mime or "image/jpeg"))
    if not images:
        raise HTTPException(status_code=422, detail="empty_image")
    try:
        session, reply = await agent.image_site_round(session, images)
    except LLMError as exc:
        logger.exception("plan/images llm_error: %s", exc)
        raise HTTPException(status_code=502, detail="llm_error") from exc
    store.save(session)
    return _plan_turn_body(session, reply, None)


async def _make_alt_engine_plan(agent, session, store):
    """R25d both：同一贴文再产一份「引擎自排」行程。

    复制会话（sequence_choice=replan、清空盘面）→ 重排缝（引擎原生）→
    落一个新会话（alt-*）并存储；引擎未服务时返回 None（主盘不受影响）。"""
    from app.services.trip_solver.live import replan_session_via_trip_solver

    alt = session.model_copy(deep=True)
    alt.session_id = "alt-%s" % uuid.uuid4().hex[:16]
    alt.state = "planning"
    alt.plan = None
    alt.assumptions = []
    alt.pending_sites = []
    alt.pending_sites_source = "link"
    # 对照版（引擎自排版）是拿来对比的，不开景点清单确认轮（2026-11-29）
    alt.sites_confirmed = True
    alt.sequence_choice = "replan"
    alt.alt_role = "engine"
    # R28 回链：引擎版上「回到我写的顺序」指回主会话。
    alt.alt_session_id = session.session_id
    outcome = await asyncio.to_thread(
        replan_session_via_trip_solver,
        alt,
        store=get_poi_detail_store(),
        weather_lookup=partial(daily_weather_text, get_session_factory()),
    )
    plan = getattr(outcome, "plan", None)
    if plan is None:
        return None
    alt.plan = plan
    alt.assumptions = list(getattr(plan, "assumptions", []) or [])
    alt.state = "ready"
    store.save(alt)
    return alt


def _find_visit_item(plan, item_id: str) -> VisitItem | None:
    for day in plan.days:
        for item in day.items:
            if isinstance(item, VisitItem) and item.item_id == item_id:
                return item
    return None


@router.post("/plan/{session_id}/items/{item_id}/pin")
async def pin_plan_item(
    session_id: str,
    item_id: str,
    request: PlanPinRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """钉住/取消钉住（iron rule 19）：pinned 的项目引擎不重排时间。"""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    item = _find_visit_item(session.plan, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="item_not_found")
    if request.pinned and item.start_time is None:
        raise HTTPException(status_code=422, detail="pinned_requires_time")
    item.pinned = request.pinned
    # 用户手钉：清软钉（铁律 19）；取消钉住同时释放软钉
    item.soft_pin = False
    await agent.refresh_legs(session)
    store.save(session)
    reply = (
        L(f"已钉住 {item.name}", f"Pinned {item.name}")
        if request.pinned
        else L(f"已取消钉住 {item.name}", f"Unpinned {item.name}")
    )
    return _plan_turn_body(session, reply, None)


@router.post("/plan/{session_id}/items/{item_id}/delete")
async def delete_plan_item(
    session_id: str,
    item_id: str,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """删除按钮 = 用户对这一项的明确同意：mutate 不带 old_plan，rule 19
    不拦按钮删除；删除结果回写行程中心（记入「不想去」）。"""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    item = _find_visit_item(session.plan, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="item_not_found")
    plan_before = session.plan
    day_of_item = next(d for d in plan_before.days if item in d.items)
    diffs = [DiffOp(op="remove", item_id=item_id)]
    # 2026-11-13 续（每天出发点是 HOTEL）：删夜卡=这一晚不住店，次日
    # 「🏨 从酒店出发」晨卡一并移除——否则次日仍声称从酒店出发。
    pair = paired_hotel_card(plan_before.days, item) if is_hotel_night(item) else None
    if pair is not None:
        diffs.append(DiffOp(op="remove", item_id=pair.item_id))
    # 删掉这张卡后，当天后面的卡要跟着上移补位（2026-11-15 用户：删
    # 天安门后故宫没做相应调整）——删除位置之后的用户手钉卡会挡住
    # 重排，回复里点名说明，别让用户以为没生效。
    follow_pinned = [
        i.name
        for i in list(day_of_item.items)[list(day_of_item.items).index(item) + 1 :]
        if isinstance(i, VisitItem)
        and i.pinned
        and not i.soft_pin
        and not getattr(i, "must", False)
    ]
    new_plan, _, _ = mutate(
        plan_before,
        diffs,
        poi_hours=[],
        post_apply=lambda p: reanchor_hotel_cards(p.days, keep_ids={item_id}),
    )
    session.plan = new_plan
    affected_days = {item.day}
    if pair is not None:
        affected_days.add(pair.day)
    agent.reflow_after_delete(session, days=affected_days)
    # 2026-11-14：未保存行程里新建的排除行同样是草稿（看板不显示）
    agent.sync_removals_to_trip_items(plan_before, diffs, session=session)
    await agent.refresh_legs(session)
    store.save(session)
    if pair is not None:
        reply = L(
            f"已删除 {item.name}（次日「从酒店出发」晨卡一并移除），已记入不想去",
            f"Deleted {item.name} (next day's 'depart from hotel' card removed "
            "too) — recorded under 'not interested'",
        )
    else:
        reply = L(
            f"已删除 {item.name}，已记入不想去",
            f"Deleted {item.name} — recorded under 'not interested'",
        )
    if follow_pinned:
        pinned_names = "、".join(follow_pinned)
        pinned_names_en = ", ".join(follow_pinned)
        reply += L(
            f"（后面的{pinned_names}是钉住的，保持原时间；要跟着上移可先在卡上解钉）",
            f" ({pinned_names_en} stay pinned at their times; "
            "unpin them to let them shift up)",
        )
    return _plan_turn_body(session, reply, None)


class PlanMoveRequest(BaseModel):
    day: int = Field(ge=1)
    after_item_id: str | None = Field(default=None, max_length=32)


@router.post("/plan/{session_id}/items/{item_id}/move")
async def move_plan_item(
    session_id: str,
    item_id: str,
    request: PlanMoveRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """规划页拖拽（2026-10-24）：同天重排 / 跨天移动。用户顺序权威——
    引擎不跑 solver 重优化，清空受影响天非 pinned 景点时间后按新顺序
    重排时链（纯计算）；pinned 项 422 拒绝（前端无把手）。"""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    try:
        _, _, notes = await agent.move_item(
            session, item_id, new_day=request.day, after_item_id=request.after_item_id
        )
    except ValueError as exc:
        code = str(exc)
        if code == "item_not_found":
            raise HTTPException(status_code=404, detail="item_not_found") from None
        raise HTTPException(status_code=422, detail=code) from None
    await agent.refresh_legs(session)
    # 傍晚/夜间腿的收尾收口（2026-12-04 用户实报「拖到前一天晚上失败」）：
    # 腿按落点退到 19:30 之后，到达城入住卡若还压在腿前、夜卡城还写着出发城，
    # 用户看到的就是「飞了但没到」——与 GET 读闸同口径就地收口：①先飞行后
    # 入住（reseat）②住宿卡拨回实际睡的那座城（sync_stay_cities，只动占位
    # 卡、幂等）。两闸都是纯计算，异常不阻断这次拖拽。
    try:
        for _note in _reseat_arrival_hotel_after_intercity(session, agent):
            logger.warning("plan/session %s move-hotel-reseat: %s", session_id, _note)
        if session.plan is not None:
            sync_stay_cities(session.plan.days)
            # 夜卡按「末件收尾 + 30」顺延（只后移不回拨）：晚班落地后夜卡
            # 不能压在晚饭卡里（19:00 落地 vs 19:30 夜卡 vs 19:00-20:30 晚餐）。
            reanchor_hotel_nights(session.plan.days)
    except Exception:  # noqa: BLE001
        logger.warning(
            "plan/session %s move post-pass failed", session_id, exc_info=True
        )
    store.save(session)
    reply = L("已按你的顺序调整", "Reordered to your sequence") + (
        f"（{'；'.join(notes)}）" if notes else ""
    )
    return _plan_turn_body(session, reply, None)


class PlanRetimeRequest(BaseModel):
    start_time: time  # "HH:MM"


@router.post("/plan/{session_id}/items/{item_id}/retime")
async def retime_plan_item(
    session_id: str,
    item_id: str,
    request: PlanRetimeRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """规划页点时间戳改时间（2026-10-24）：用户显式设时最高优先（pinned
    也允许改）；改后该景点成固定锚点，当天其余非 pinned 景点围绕它按
    顺序游标重排并按时间排序。"""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    try:
        _, summary, notes = agent.retime_item(
            session, item_id, start=request.start_time
        )
    except ValueError as exc:
        code = str(exc)
        if code == "item_not_found":
            raise HTTPException(status_code=404, detail="item_not_found") from None
        raise HTTPException(status_code=422, detail=code) from None
    await agent.refresh_legs(session)
    store.save(session)
    base = (
        summary.change_summary[0]
        if summary.change_summary
        else L("已调整时间", "Time updated")
    )
    reply = base + (f"（{'；'.join(notes)}）" if notes else "")
    return _plan_turn_body(session, reply, None)


class PlanDurationRequest(BaseModel):
    # 停留时长（分钟）：15 下限=再短就不值得单开一张卡；720 上限=一整天
    minutes: int = Field(ge=15, le=720)


@router.post("/plan/{session_id}/items/{item_id}/duration")
async def set_plan_item_duration(
    session_id: str,
    item_id: str,
    request: PlanDurationRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """行程卡编辑面板改停留时长（2026-11-16 用户拍板「site edit button

    should able to change duration in addition to site name」）：与
    /retime 同款用户权威路径——本卡成固定锚点（开始时刻保留、结束=开始+
    新时长），当天其余非钉住件按序重排并按时间排序。酒店卡/系统餐位是
    系统骨架（时长由规则算）→ 422 duration_locked。
    """
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    try:
        _, summary, notes = agent.set_item_duration(
            session, item_id, minutes=request.minutes
        )
    except ValueError as exc:
        code = str(exc)
        if code == "item_not_found":
            raise HTTPException(status_code=404, detail="item_not_found") from None
        raise HTTPException(status_code=422, detail=code) from None
    await agent.refresh_legs(session)
    store.save(session)
    base = (
        summary.change_summary[0]
        if summary.change_summary
        else L("已改停留时长", "Visit length updated")
    )
    reply = base + (f"（{'；'.join(notes)}）" if notes else "")
    return _plan_turn_body(session, reply, None)


def _resolve_taxi_chain(plan, taxi_id: str) -> tuple[str, int]:
    """打车卡 → (去程班次卡 id, 班次起−链起点 gap)。

    taxi-board-* 是响应副本渲染件（legs.attach_outbound_taxi_cards 派生：
    id = 前缀 + 去程卡后缀；起点可能被前卡钳位）。在响应同形状盘面上实测
    班次起−打车起 的 gap（含缓冲15/叫车15/车程），agent.set_chain_time 用
    同一 gap 反推每班候选的链起点。解析不到=盘面已变 → item_not_found。
    """
    from app.services.itinerary.legs import TAXI_BOARD_PREFIX
    from app.services.trip_solver.assembly.materialize import (
        OUTBOUND_CARD_PREFIX,
    )

    tid = str(taxi_id or "")
    if not tid.startswith(TAXI_BOARD_PREFIX):
        raise ValueError("item_not_found")
    owner_id = OUTBOUND_CARD_PREFIX + tid[len(TAXI_BOARD_PREFIX) :]
    for day in getattr(plan, "days", None) or []:
        taxi = next(
            (i for i in day.items or [] if str(getattr(i, "item_id", "") or "") == tid),
            None,
        )
        if taxi is None:
            continue
        owner = next(
            (
                i
                for i in day.items or []
                if str(getattr(i, "item_id", "") or "") == owner_id
            ),
            None,
        )
        if owner is None or taxi.start_time is None or owner.start_time is None:
            raise ValueError("item_not_found")
        gap = (
            owner.start_time.hour * 60
            + owner.start_time.minute
            - taxi.start_time.hour * 60
            - taxi.start_time.minute
        )
        if gap <= 0:
            raise ValueError("item_not_found")
        return owner_id, gap
    raise ValueError("item_not_found")


class PlanDepartureRequest(BaseModel):
    item_id: str
    direction: Literal["out", "return"] = "out"
    depart: str  # "HH:MM"
    # bus=点选班次/桥卡语义（默认，chips 与 R20 桥卡不变）；leave=意图时刻
    # 落班次链（打车卡/班次日晨卡，R26「酒店、打车等时间也要能改」）。
    mode: Literal["bus", "leave"] = "bus"


@router.post("/plan/{session_id}/departure")
async def select_plan_departure(
    session_id: str,
    request: PlanDepartureRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """接驳卡点选班次重排（2026-11-16 用户拍板「班次可以点击选取重排」）：

    去程点选 → 晨卡按该班次回算离店时刻（离店 = 班次 − 打车含早高峰）；
    返程点选 → 景区卡按该返程班次回推离场时刻；当天其余件按序重排。
    点选值落卡，后续重建不被默认班次覆盖。
    leg-bridge-* 桥卡（响应副本渲染件）也走本端点：出发时刻=上一站结束——
    在响应同形状探针盘面上解析桥卡→上一站（bridges.resolve_bridge_prev），
    落 agent.set_leg_departure（R20 2026-11-23「乘车去下一站的时间应该
    也可以编辑」）。
    mode="leave"（R26 2026-11-23「酒店、打车等所有卡的时间都要能改」）：
    打车卡/班次日晨卡给意图时刻 → 解析打车卡到去程卡 + 实测链 gap，落
    agent.set_chain_time（按班次链取最近一班整链重锚）；城内日晨卡回落
    plain retime。
    """
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    raw = (request.depart or "").strip()
    try:
        hour, _, minute = raw.partition(":")
        depart_at = time(int(hour), int(minute[:2] or "0"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="bad_depart") from None
    try:
        if request.mode == "leave":
            # R26（2026-11-23 用户令「酒店、打车、晚餐的时间也应该同样能改」）：
            # 打车卡/班次日晨卡给意图时刻 → 按班次链落最近一班（整链重锚）。
            target = request.item_id
            taxi = False
            gap = None
            if (request.item_id or "").startswith("taxi-board-"):
                taxi = True
                target, gap = _resolve_taxi_chain(
                    _plan_for_response(session.plan), request.item_id
                )
            _, summary, notes = agent.set_chain_time(
                session, target, depart=depart_at, taxi=taxi, chain_gap=gap
            )
        elif (request.item_id or "").startswith("leg-bridge-"):
            # R20（2026-11-23 用户令「乘车去下一站的时间应该也可以编辑」）：
            # 桥卡只活在响应副本（幂等先清后挂、卡上无可编辑实体）——在
            # 响应同形状的探针盘面上解析桥卡 → 上一站，改出发时刻=把上一
            # 站调成「结束于所选时刻」（见 agent.set_leg_departure）。
            # id 解析不到=盘面已变/过期 → 404 让前端刷新重试，不静默吞。
            if request.direction != "out":
                raise ValueError("bad_direction")
            from app.services.trip_solver.assembly.bridges import (
                resolve_bridge_prev,
            )

            prev = resolve_bridge_prev(
                _plan_for_response(session.plan), request.item_id
            )
            _, summary, notes = agent.set_leg_departure(
                session, prev.item_id, depart=depart_at
            )
        else:
            _, summary, notes = agent.set_access_departure(
                session,
                request.item_id,
                direction=request.direction,
                depart=depart_at,
            )
    except ValueError as exc:
        code = str(exc)
        if code == "item_not_found":
            raise HTTPException(status_code=404, detail="item_not_found") from None
        raise HTTPException(status_code=422, detail=code) from None
    await agent.refresh_legs(session)
    store.save(session)
    base = (
        summary.change_summary[0]
        if summary.change_summary
        else L("已按所选班次重排", "Re-planned on the selected departure")
    )
    reply = base + (f"（{'；'.join(notes)}）" if notes else "")
    return _plan_turn_body(session, reply, None, _r87_guard=False)


class PlanTransferModeRequest(BaseModel):
    mode: Literal["train", "flight"]


def _intercity_manual_change_notes(session: PlanSession) -> list[str]:
    """R57c（2026-11-29）：手动改乘/回填班次号后的目的地钉住冲突披露。

    R56d 的守卫/回改只覆盖 GET 读闸自动改班；用户在规划页手动改乘
    （mode/number 端点）属显式意图，不回改、不拒绝——但目的地当天
    钉住卡早于新到达的矛盾必须当轮说清（R59b 实录「先游北京再登机」
    盘）。类级判据与 heal 同源：傍晚（出发≥12:00）城际腿 + to_city
    钉住非交通卡 start<到达。酒店卡由
    ``_reseat_arrival_hotel_after_intercity`` 负责重座，不在此列。
    """
    plan = session.plan
    if plan is None:
        return []
    notes: list[str] = []
    seen: set[str] = set()
    for day in plan.days:
        for xfer in day.items or []:
            if not isinstance(xfer, TransferItem):
                continue
            if (
                not xfer.from_city
                or not xfer.to_city
                or xfer.start_time is None
                or xfer.start_time < time(12, 0)
                or xfer.end_time is None
            ):
                continue
            to_norm = _normalize_city(xfer.to_city)
            for x in day.items or []:
                if not isinstance(x, TransferItem) and x.pinned and x.start_time:
                    if _normalize_city(getattr(x, "city", "") or "") != to_norm:
                        continue
                    if x.start_time >= xfer.end_time:
                        continue
                    key = str(x.item_id or x.name or "")
                    if key in seen:
                        continue
                    seen.add(key)
                    hh = f"{x.start_time.hour:02d}:{x.start_time.minute:02d}"
                    arr = f"{xfer.end_time.hour:02d}:{xfer.end_time.minute:02d}"
                    notes.append(
                        L(
                            f"「{x.name}」钉住 {hh}，早于 {xfer.from_city}→"
                            f"{xfer.to_city} 的到达 {arr}——可改选上午班，"
                            f"或在卡片上调整时间",
                            f'"{x.name}" is pinned at {hh}, earlier than the '
                            f"{xfer.from_city}→{xfer.to_city} arrival at {arr} — "
                            f"pick a morning departure or adjust the card",
                        )
                    )
    return notes


def _record_leg_override(session, item_id: str) -> None:
    """R84（2026-12-04）：手动改乘/班次号落 session 级 per-leg 权威（OD 键）。

    此前手动选择只活在旧 plan 的 TransferItem 上——引擎重解（replan）由
    materialize 重建全部腿，逐腿选择即丢。落 session 后由重解缝透传进
    快照、物化建腿时应用（铁律19 用户权威跨 replan 存活）。OD 键去「市」
    归一；A→B 与 B→A 各自独立。
    """
    plan = getattr(session, "plan", None)
    if plan is None:
        return
    for _day in plan.days or []:
        for _it in _day.items or []:
            if getattr(_it, "item_id", None) != item_id:
                continue
            if not isinstance(_it, TransferItem):
                return
            _frm = _normalize_city(getattr(_it, "from_city", "") or "")
            _frm = _frm.removesuffix("市")
            _to = _normalize_city(getattr(_it, "to_city", "") or "")
            _to = _to.removesuffix("市")
            if not _frm or not _to:
                return
            ov: dict[str, str] = {}
            _mode = str(getattr(_it, "mode", "") or "").strip()
            if _mode in ("train", "flight"):
                ov["mode"] = _mode
            _no = (
                getattr(_it, "flight_no", None) or getattr(_it, "train_no", None) or ""
            ).strip()
            if _no:
                ov["number"] = _no
            if ov:
                _overrides = dict(getattr(session, "leg_overrides", None) or {})
                _overrides["%s>%s" % (_frm, _to)] = ov
                session.leg_overrides = _overrides
            return


@router.post("/plan/{session_id}/transfers/{item_id}/mode")
async def switch_transfer_mode(
    session_id: str,
    item_id: str,
    request: PlanTransferModeRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """路途行程改乘（2026-11-04 规划页）：飞机/火车二选一，按真实乘车日
    重查班次回填时刻并重排受影响天。查不到班次 422（no_flight_found /
    no_train_found），旧腿原样保留。"""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    try:
        _, summary, notes = await agent.switch_transfer_mode(
            session, item_id, mode=request.mode
        )
    except ValueError as exc:
        code = str(exc)
        if code == "item_not_found":
            raise HTTPException(status_code=404, detail="item_not_found") from None
        raise HTTPException(status_code=422, detail=code) from None
    except PoiStoreUnavailableError:
        # 班次重查链路库降级：干净 503 与 plan/start 同口径（PR 评审 rule 3）。
        logger.warning("plan/transfers_mode poi_store_unavailable")
        raise HTTPException(status_code=503, detail="poi_store_unavailable")
    try:
        await agent.refresh_legs(session)
    except PoiStoreUnavailableError:
        # 实测腿刷新是增强步骤：库降级保留直线估算，不挡已生效的改乘。
        logger.warning("plan/transfers_mode refresh poi_store_unavailable")
    # R57c：到达城酒店卡重座 + 目的地钉住冲突当轮披露（手动改乘同样适用）。
    notes = (
        list(notes)
        + _reseat_arrival_hotel_after_intercity(session, agent)
        + _intercity_manual_change_notes(session)
    )
    # R84：改乘权威落 session（跨引擎重解存活）。
    _record_leg_override(session, item_id)
    store.save(session)
    base = (
        summary.change_summary[0]
        if summary.change_summary
        else L("已改乘", "Transport switched")
    )
    reply = base + (f"（{'；'.join(notes)}）" if notes else "")
    return _plan_turn_body(session, reply, None)


class PlanTransferNumberRequest(BaseModel):
    number: str = Field(min_length=2, max_length=8)  # 航班号/车次号原文


@router.post("/plan/{session_id}/transfers/{item_id}/number")
async def set_transfer_number(
    session_id: str,
    item_id: str,
    request: PlanTransferNumberRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """路途行程输入航班号/车次号（2026-11-04 规划页）：格式校验 → 班次库
    查询 → 命中回填真实起降/到发时刻并按班次改写腿别（输入航班号该腿即
    成航班）。查无此班 422 number_not_found；格式不符 422 bad_number_format。"""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    try:
        _, summary, notes = await agent.set_transfer_number(
            session, item_id, number=request.number
        )
    except ValueError as exc:
        code = str(exc)
        if code == "item_not_found":
            raise HTTPException(status_code=404, detail="item_not_found") from None
        raise HTTPException(status_code=422, detail=code) from None
    except PoiStoreUnavailableError:
        # 班次查询链路库降级：干净 503 与 plan/start 同口径（PR 评审 rule 3）。
        logger.warning("plan/transfers_number poi_store_unavailable")
        raise HTTPException(status_code=503, detail="poi_store_unavailable")
    try:
        await agent.refresh_legs(session)
    except PoiStoreUnavailableError:
        # 实测腿刷新是增强步骤：库降级保留直线估算，不挡已生效的班次回填。
        logger.warning("plan/transfers_number refresh poi_store_unavailable")
    # R57c：到达城酒店卡重座 + 目的地钉住冲突当轮披露（班次号回填同理）。
    notes = (
        list(notes)
        + _reseat_arrival_hotel_after_intercity(session, agent)
        + _intercity_manual_change_notes(session)
    )
    # R84：班次号权威落 session（跨引擎重解存活）。
    _record_leg_override(session, item_id)
    store.save(session)
    base = (
        summary.change_summary[0]
        if summary.change_summary
        else L("班次时刻已更新", "Schedule times updated")
    )
    reply = base + (f"（{'；'.join(notes)}）" if notes else "")
    return _plan_turn_body(session, reply, None)


@router.post("/plan/{session_id}/transfers/{item_id}/booking-links")
async def transfer_booking_links(
    session_id: str,
    item_id: str,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    store: PlanSessionStore = Depends(get_plan_sessions),
    settings: Settings = Depends(get_settings),
) -> dict:
    """路途行程订票跳转渠道卡（2026-11-04 规划页；铁律 22/23）：服务端
    组装成品深链（机票=携程/去哪儿/飞猪，火车=12306 全国统一价单卡）+
    退改摘要；前端过 bkConfirm 浮层后才 window.open。驾车/公交腿 422
    booking_unavailable（同城段无票可订）。"""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    transfer = _find_transfer_item(session.plan, item_id)
    if transfer is None:
        raise HTTPException(status_code=404, detail="item_not_found")
    if transfer.mode not in ("train", "flight"):
        raise HTTPException(status_code=422, detail="booking_unavailable")
    date = _leg_date_iso(session.start_date or session.plan.start_date, transfer.day)
    try:
        if transfer.mode == "flight":
            # 无出发日期时 date 传空串：渠道列表页照常打开（无日期预填），
            # 不伪造哨兵日期。
            return flight_offer_cards(
                transfer.from_city,
                transfer.to_city,
                date,
                settings=settings,
            )
        return await train_offer_cards(
            transfer.from_city, transfer.to_city, date, settings=settings
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_booking") from exc
    except Exception as exc:
        # 渠道上游（12306 班次库等）故障不裸 500：502 + 日志，前端可重试。
        logger.warning("transfer booking links upstream failed: %r", exc)
        raise HTTPException(
            status_code=502, detail="booking_service_unavailable"
        ) from exc


class PlanReplaceRequest(BaseModel):
    # 库内选中项的名字（H5 /api/pois/search 下拉选中后携带；replace 按
    # 条目所在城 + 精确同名落实，防止跨城/模糊误换）
    name: str = Field(min_length=1, max_length=64)


@router.post("/plan/{session_id}/items/{item_id}/replace")
async def replace_plan_item(
    session_id: str,
    item_id: str,
    request: PlanReplaceRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """行程卡「换景点」（2026-11-01 拍板：景点名可编辑，拿关键字去库
    里匹配）：条目原位换成库内精确同名 POI，当天按游标链重排。无同名
    422 no_match（H5 端引导留空）；与行程内重复 422 duplicate_in_plan；
    系统餐位（soft_pin 餐件）422 meal_slot_locked。"""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    try:
        _, summary, notes = await agent.replace_item(
            session, item_id, name=request.name
        )
    except ValueError as exc:
        code = str(exc)
        if code == "item_not_found":
            raise HTTPException(status_code=404, detail="item_not_found") from None
        raise HTTPException(status_code=422, detail=code) from None
    await agent.refresh_legs(session)
    store.save(session)
    base = (
        summary.change_summary[0] if summary.change_summary else L("已替换", "Replaced")
    )
    reply = base + (f"（{'；'.join(notes)}）" if notes else "")
    return _plan_turn_body(session, reply, None)


class PlanAltInsertRequest(BaseModel):
    # 备选 chip 拖入（2026-11-14）：库内候选精确同名 + 落点（第 day 天
    # after_item_id 之后；None=当天第一个参访件之前）
    name: str = Field(min_length=1, max_length=64)
    day: int = Field(ge=1)
    after_item_id: str | None = Field(default=None, max_length=32)


@router.post("/plan/{session_id}/items/{item_id}/insert-alt")
async def insert_plan_alternative(
    session_id: str,
    item_id: str,
    request: PlanAltInsertRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
) -> dict:
    """备选 chip 拖进时间轴（2026-11-14 拍板「备选要像其它条目一样可拖，
    拖到两个条目之间就插在那里」）：把条目右侧的备选（或「想去」chip）
    拖到某天两件之间即在那里插入一张新卡——主点保留（不是点击换点）。
    当天排不下时按档号/距离让位，撤下谁写进回复与假设标注；一处都排不
    下 422 no_slot（原行程不动）。跨城落点 422 city_mismatch；行程内已有
    同名/同替代组 422 duplicate_in_plan；库里查不到 422 no_match。
    不走 refresh_legs（实测 12-30s）：腿先按 annotate 直线估价出卡，下一次
    普通回合/打开行程补实测——拖动是高频操作，不能让每次松手等半分钟。
    """
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    try:
        _, summary, notes = await agent.insert_alternative(
            session,
            item_id,
            name=request.name,
            new_day=request.day,
            after_item_id=request.after_item_id,
        )
    except ValueError as exc:
        code = str(exc)
        if code == "item_not_found":
            raise HTTPException(status_code=404, detail="item_not_found") from None
        raise HTTPException(status_code=422, detail=code) from None
    store.save(session)
    base = (
        summary.change_summary[0] if summary.change_summary else L("已插入", "Inserted")
    )
    reply = base + (f"（{'；'.join(notes)}）" if notes else "")
    return _plan_turn_body(session, reply, None)


class PlanSetHotelRequest(BaseModel):
    # 验证下拉选中的候选（H5 /api/v1/hotels/search 选中后携带）。
    # 2026-11-23 R21（用户拍板「WE ONLY ALLOW USER TO INPUT HOTEL NAME
    # AND ADDRESS」）：name 改可选——只改地址时省略 name（服务端不验证、
    # 只写地址，名称/坐标/身份不动；卡面「（城市）住 N 晚（日期）」等
    # 注释是系统派生文本，永不落用户输入）；name+坐标=直接落卡；name
    # 缺坐标=服务端重走检索链验证——绝不落未验证裸名（2026-11-07 拍板
    # 保持不变）。名称与地址都为空=422 empty_request。
    name: str | None = Field(default=None, max_length=64)
    source_poi_id: str | None = Field(default=None, max_length=64)
    address: str | None = Field(default=None, max_length=200)
    opening_hours: str | None = Field(default=None, max_length=120)
    lon: float | None = Field(default=None, ge=-180.0, le=180.0)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)


@router.post("/plan/{session_id}/items/{item_id}/set-hotel")
async def set_plan_hotel(
    session_id: str,
    item_id: str,
    request: PlanSetHotelRequest,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    agent: PlanningAgent = Depends(get_planning_agent),
    store: PlanSessionStore = Depends(get_plan_sessions),
    settings: Settings = Depends(get_settings),
    chain: list = Depends(get_search_chain),
) -> dict:
    """每晚酒店卡 / 次日晨卡 ✏️ 手输酒店名：验证后写回卡面（名称/地址/
    营业时间/坐标/poi_id 一次性写入，卡片 meta 行即亮 📍 地址）。缺坐标
    时服务端检索链验证（酒店类目命中优先，全无命中 422 no_match）；
    非酒店卡 422 not_hotel_slot。2026-11-13「到达后每天出发点是 HOTEL」：
    夜卡 ↔ 次日晨卡双向同步酒店身份（晨卡名=「🏨 从酒店出发（酒店名）」，
    夜卡名=酒店名），并回拨晨卡给足离店到首站的路程。"""
    if not x_device_id:
        raise HTTPException(status_code=400, detail="missing_device_id")
    session = store.get(session_id, device_id=x_device_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    if session.plan is None:
        raise HTTPException(status_code=400, detail="no_plan")
    item = _find_visit_item(session.plan, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="item_not_found")
    if not (is_hotel_night(item) or is_hotel_morning(item)):
        raise HTTPException(status_code=422, detail="not_hotel_slot")
    name = (request.name or "").strip()
    lon, lat = request.lon, request.lat
    address = (request.address or "").strip() or None
    opening_hours = request.opening_hours
    poi_id = request.source_poi_id
    if not name and not address:
        # R21：名称与地址都为空=没有可写内容（只收这两个输入面）。
        raise HTTPException(status_code=422, detail="empty_request") from None
    if name and (lon is None or lat is None):
        hits = await search_hotel_candidates(chain, settings, name, item.city or None)
        best = next((h for h in hits if h["is_hotel"]), hits[0] if hits else None)
        if best is None or not best.get("name"):
            raise HTTPException(status_code=422, detail="no_match") from None
        name = best["name"]
        poi_id = best.get("source_poi_id") or poi_id
        address = address or best.get("address")
        opening_hours = opening_hours or best.get("opening_hours")
        loc = best.get("location")
        if isinstance(loc, dict):
            lon, lat = loc.get("lon"), loc.get("lat")
    if name:
        item.name = hotel_morning_label(name) if is_hotel_morning(item) else name
        item.poi_id = poi_id
        item.address = address
        item.opening_hours = opening_hours
        item.location = (
            GeoPoint(lon=lon, lat=lat) if lon is not None and lat is not None else None
        )
        # 2026-11-13 续：一次 ✏️ 铺开整段住宿（夜卡↔晨卡对 + 同城连续夜里
        # 尚未验证的占位卡一起写上同一家酒店），随后全卡按当天首/末件顺延。
        _, filled = sync_hotel_stay(session.plan.days, item, hotel_name=name)
    else:
        # R21 地址直输（2026-11-23 拍板「WE ONLY ALLOW USER TO INPUT HOTEL
        # NAME AND ADDRESS」）：只写地址——名称/坐标/营业时间/身份一律
        # 不动（「回酒店·夜间休息（城市）住 N 晚（日期）」是前端
        # hotelStayLabel 的系统派生文本，不在可编辑面内）。地址按住宿段
        # 铺开：占位卡继承；已验证卡=同一家（poi/坐标同源）才同步地址，
        # 别家酒店绝不覆盖。
        item.address = address
        night_day = item.day if is_hotel_night(item) else item.day - 1
        stay_lo, stay_hi = hotel_stay_bounds(session.plan.days, night_day)
        by_day = {dp.day: dp for dp in session.plan.days}
        filled = 0
        for d in range(stay_lo, stay_hi + 1):
            cards = [_night_card_of(by_day.get(d))]
            morning = _morning_card_of(by_day.get(d + 1))
            if morning is not None:
                cards.append(morning)
            for card in cards:
                if card is None or card is item:
                    continue
                if _hotel_placeholder(card) or _same_hotel(card, item):
                    card.address = address
                    filled += 1
    reanchor_hotel_cards(session.plan.days)
    try:
        await agent.refresh_legs(session)
    except PoiStoreUnavailableError:
        # 实测腿刷新是增强步骤：库降级保留直线估算，不挡已写回的酒店卡。
        logger.warning("plan/set_hotel refresh poi_store_unavailable")
    store.save(session)
    addr_zh = f"（{address}）" if address else ""
    addr_en = f" ({address})" if address else ""
    extra_zh = f"，同段住宿其余 {filled} 张卡已同步" if filled else ""
    extra_en = f", synced {filled} more card(s) of this stay" if filled else ""
    if name:
        reply = L(
            f"已验证并填入酒店「{name}」" + addr_zh + extra_zh,
            f'Verified hotel "{name}"' + addr_en + extra_en,
        )
    else:
        reply = L(
            "已更新酒店地址" + addr_zh + extra_zh,
            "Hotel address updated" + addr_en + extra_en,
        )
    return _plan_turn_body(session, reply, None)
