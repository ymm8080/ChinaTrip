"""F-30 materialise_plan: Solution -> ItineraryPlan.

Cards start/end come from solution intervals; access-leg fields and the
independent outbound/return cards come from the *same* F-14 intervals the model
constrained (card == leg by construction — the legacy
``attach_return_cards`` reads annotate_legs' display chain instead, so
assembly synthesises the transfer cards from the authoritative solution
intervals directly). A requested item not present becomes an
``unplaced`` entry with reason codes + bilingual reason; an untimed
requested card cannot exist by type (SolutionItem always carries
minutes).
"""

from __future__ import annotations

from datetime import time
from typing import TYPE_CHECKING, Optional

from ...itinerary.hotfix_1117 import _is_landmark
from ...itinerary.item_ids import ensure_unique_item_ids
from ...itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    TransferItem,
    UnplacedCandidate,
    VisitItem,
)
from ...itinerary.rules import SHUTTLE_BOARD_BUFFER_MINUTES, TAXI_HAIL_MINUTES
from ...itinerary.stay_city import apply_stay_cities
from ...lang_ctx import L, get_lang
from ..model.c05_c08 import DEFAULT_GATEWAY_TAXI_MINUTES
from ..model.certificate import render_reason
from ..snapshot import snapshot_hash

if TYPE_CHECKING:  # pragma: no cover
    from ..types import FactSnapshot, Solution

RETURN_CARD_PREFIX = "access-return-"
OUTBOUND_CARD_PREFIX = "access-out-"
RETURN_HINT = {
    "zh": "游玩结束后按返程班次回城（独立回城卡）",
    "en": "Return shuttle after the visit (separate return card)",
}


def _hhmm(minutes: int) -> time:
    return time(minutes // 60 % 24, minutes % 60)


def _even_split_windows(cities: list[str], days: int) -> dict[str, tuple[int, int]]:
    """legacy `_city_day_ranges` 的均分口径（city_days/origin_days 双缺省时）。

    C-17 `city_day_windows` 在无显式分城天数时只给非末位目的地各 1 天（窗仅
    作约束用），与出行的实际日窗（legacy 均分）不同；派生卡城标必须跟盘面
    的实际日窗走，所以这里镜像 legacy 均分：开放行程目的地均分、余数给后面
    的城；闭合行程尾城只作返程标记、末位真实目的地吃满到 days。
    """

    def _n(city) -> str:
        return str(city or "").strip().removesuffix("市")

    dests = cities[1:] if len(cities) > 1 else cities
    if len(dests) <= 1:
        return {_n(dests[0]): (1, days)} if dests else {}
    closed = _n(dests[-1]) == _n(cities[0])
    if not closed:
        base = days // len(dests)
        rem = days % len(dests)
        starts = [1]
        for k, _city in enumerate(dests[:-1]):
            stay = base + (1 if k >= len(dests) - rem else 0)
            starts.append(max(starts[-1] + 1, min(starts[-1] + stay, days)))
        windows: dict[str, tuple[int, int]] = {}
        for c, city in enumerate(dests):
            start = starts[c]
            end = starts[c + 1] - 1 if c + 1 < len(dests) else days
            windows[_n(city)] = (start, max(start, end))
        return windows
    real = dests[:-1]
    if not real:
        return {}
    activity = max(days - 1, len(real))
    base = activity // len(real)
    rem = activity % len(real)
    starts = [1]
    for k, _city in enumerate(real[:-1]):
        stay = base + (1 if k < rem else 0)
        starts.append(max(starts[-1] + 1, min(starts[-1] + stay, days)))
    starts.append(days)  # 尾城=归程日起点
    seq = list(real) + [dests[-1]]
    windows = {}
    for c, city in enumerate(seq):
        start = starts[c]
        if c + 1 < len(seq) and c + 1 < len(real):
            end = starts[c + 1] - 1
        else:
            end = days  # 末位真实目的地吃满到 days（返程日白天归它）
        windows[_n(city)] = (start, max(start, end))
    return windows


def _base_city(snapshot: "FactSnapshot", day: int) -> str:
    """Day → city label for synthetic cards (shuttle out/return, fallbacks).

    2026-12-05 it-35388ff7afd7: the old naive index (cities[day-1]) labelled
    every synthetic card after the city count with the *last* route city —
    Day 3 of a 9-day [北京, 西安, 上海] trip got 上海 shuttle cards, so the H5
    day header (first non-morning card's city) read「第 3 天 · 上海」. Resolve
    through the same per-city day windows the plan uses (city_days /
    origin_days aware; legacy even split when both are absent) and keep the
    naive index only as a last resort.
    """
    cities = [c for c in (snapshot.request.cities or ()) if c] or ["?"]
    if len(cities) == 1:
        return cities[0]
    try:
        from ..model.c17_city_days import city_day_windows

        days = int(getattr(snapshot.request, "days", 0) or 0) or day
        city_days = dict(getattr(snapshot.request, "city_days", None) or {})
        origin_days = int(getattr(snapshot.request, "origin_days", 0) or 0)
        if city_days or origin_days >= 1:
            windows = city_day_windows(cities, days, city_days, origin_days=origin_days)
        else:
            windows = _even_split_windows(cities, days)
        if windows:
            by_key = {}
            for city in cities:
                by_key.setdefault(str(city).strip().removesuffix("市"), city)
            hits = [
                (lo, hi, city) for city, (lo, hi) in windows.items() if lo <= day <= hi
            ]
            if hits:
                # Narrowest window wins（闭合尾城停留窗与出发点同名时以尾段为准）
                hits.sort(key=lambda t: (t[1] - t[0], t[0]))
                return by_key.get(hits[0][2], hits[0][2])
            if _is_closed_trip(snapshot) and day >= days:
                return cities[0]  # 纯返程日：回出发城
            last_hi, last_lo, last_city = -1, -1, None
            for city, (lo, hi) in windows.items():
                if (hi, lo) > (last_hi, last_lo):
                    last_hi, last_lo, last_city = hi, lo, city
            if last_city is not None:
                return by_key.get(last_city, last_city)
    except Exception:  # noqa: BLE001 - 窗口推导失败退旧口径
        pass
    return cities[min(day - 1, len(cities) - 1)]


def _is_closed_trip(snapshot: "FactSnapshot") -> bool:
    cities = [c for c in (snapshot.request.cities or ()) if c]
    if len(cities) < 2:
        return False

    def _n(c: str) -> str:
        return str(c or "").strip().removesuffix("市")

    return _n(cities[0]) == _n(cities[-1])


def _day_label(items, snapshot: "FactSnapshot", day: int) -> str:
    """R13o②：天的 base_city 按当天实际在排的卡取多数城——此前按
    请求城市序做朴素索引映射（day2=城市2），自由分配/显式分城窗下标签
    与内容错位（R13n 跨城探针：Day2/Day3 标「西安」但装的全是北京
    景点）。空日回落分城日窗（C-17 同口径），再退旧索引兜底。

    2026-11-22 闭合行程末日修正：末日晨/夜酒店卡的城市是 _base_city
    朴素索引（closed 时=出发城）——轻日多数标签被合成酒店卡劫走，末日
    被误标成出发城（返程腿语义/夜卡城市全错）。末日剔除 hotel 卡再取
    多数（游玩卡说了算）；闭合尾城真实停留窗下多数仍是尾城，口径自洽。
    """
    _closed_last = _is_closed_trip(snapshot) and day == int(snapshot.request.days or 0)
    counts: dict[str, int] = {}
    for it in items:
        if _closed_last and str(getattr(it, "category", "") or "") == "hotel":
            continue
        city = getattr(it, "city", None)
        if city:
            counts[str(city)] = counts.get(str(city), 0) + 1
    if counts:
        return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
    try:
        from ..model.c17_city_days import city_day_windows

        windows = city_day_windows(
            snapshot.request.cities,
            snapshot.request.days,
            dict(snapshot.request.city_days or {}),
            origin_days=getattr(snapshot.request, "origin_days", 0) or 0,
        )
        for city, win in windows.items():
            if win[0] <= day <= win[1]:
                return city
    except Exception:  # noqa: BLE001 - 窗口推导失败退旧口径
        pass
    return _base_city(snapshot, day)


def _location(cand) -> Optional[GeoPoint]:
    if cand.lon is None or cand.lat is None:
        return None
    return GeoPoint(lon=float(cand.lon), lat=float(cand.lat))


def compact_days(plan, snapshot):
    """R2 deterministic day compaction (timing-only, barrier-aware).

    Movable cards pull left inside their windows; FIXED cards -- system
    meals, shuttle/return cards, user pins -- act as immovable barriers
    the pass must not overlap; inter-card gaps use the audit formula
    max(30, taxi(km)). Placement/order/durations never change.
    """
    from datetime import time as _time

    from ..inputs.hours_caps import parse_first_window
    from ..inputs.travel import haversine_km

    def _taxi_gap(a_item, b_item):
        # R13o①：城际腿卡（TransferItem）无坐标字段——getattr 口径，
        # 前件是城际腿时按 30 分钟接驳地板。
        la = getattr(a_item, "location", None)
        lb = getattr(b_item, "location", None)
        if la is None or lb is None:
            return 30
        km = haversine_km(la.lon, la.lat, lb.lon, lb.lat)
        ride = min(180, round(km * 1.3 / 35.0 * 60))
        return max(30, ride + 30)

    def _m(item):
        return item.start_time.hour * 60 + item.start_time.minute

    def _set(item, target, dur):
        end = target + dur
        item.start_time = _time(target // 60 % 24, target % 60)
        item.end_time = _time(end // 60 % 24, end % 60)

    cand_by_poi = {c.poi_id: c for c in snapshot.candidates if c.poi_id}
    # R9-1：day1_start 地板（C-04 同源解析）——压实起点不得早于用户
    # 指定的首日出发时刻（brief「LEAVE HOTEL ON 11AM」），否则拉左会把
    # 合规解压回 08:30/开窗早档
    day1_floor = None
    _d1 = getattr(getattr(snapshot, "request", None), "day1_start", None)
    if _d1:
        try:
            _hh, _mm = str(_d1).split(":")
            day1_floor = int(_hh) * 60 + int(_mm)
        except ValueError:
            day1_floor = None
    _arr_day = getattr(getattr(snapshot, "request", None), "arrival_day", None)
    _dep_day = getattr(getattr(snapshot, "request", None), "departure_day", None)
    arrival_day_floor = (None, 0)
    departure_day_cap: dict = {}
    if _arr_day:
        from ..model.c05_c08 import _hhmm as _c05_hhmm
        from ..model.c05_c08 import arrival_floor_for

        _at = _c05_hhmm(getattr(snapshot.request, "arrival_time", None))
        if _at is not None:
            arrival_day_floor = (
                int(_arr_day),
                _at
                + arrival_floor_for(getattr(snapshot.request, "arrival_mode", None)),
            )
    if _dep_day:
        from ..model.c05_c08 import _hhmm as _c05_hhmm
        from ..model.c05_c08 import arrival_floor_for

        _dt2 = _c05_hhmm(getattr(snapshot.request, "departure_time", None))
        if _dt2 is not None:
            departure_day_cap[int(_dep_day)] = _dt2 - arrival_floor_for(
                getattr(snapshot.request, "departure_mode", None)
            )
    for day in plan.days:
        timed = [i for i in day.items if i.start_time is not None]
        # R21b：酒店晨/夜锚是固定件（此前靠 synthetic 旗，旗已随「酒店卡
        # 可编辑」拍板摘除——按 category 类级判定，legacy 同语义）。
        fixed = [
            i
            for i in timed
            # R13o①：城际腿卡（TransferItem）=固定屏障（无 category 字段，
            # 此前 (i.category or "") 直接 AttributeError——只在带城际卡的
            # 引擎计划上炸）。
            if not isinstance(i, VisitItem)
            or (i.category or "") == "hotel"
            or getattr(i, "synthetic", False)
            or (i.category or "") in ("transfer", "transport", "food")
            or getattr(i, "access_mode", None)
            or getattr(i, "pinned", False)
        ]
        movable = [
            i for i in timed if i not in fixed and not getattr(i, "pinned", False)
        ]
        if not movable:
            continue
        # R12-M2 排序雷修复（2026-11-19）：元组第三位是 VisitItem——平手
        # 时 Python 比较卡对象直接 TypeError（双卡同时刻即崩，R12 中间态
        # 双渲染实测触发过）。key 只比前两位，平手保原序（sorted 稳定）。
        barriers = sorted(
            [(_m(f), _m(f) + int(f.duration_minutes or 60), f) for f in fixed],
            key=lambda b: (b[0], b[1]),
        )

        def _earliest(card, after_min, prev_card):
            cand = cand_by_poi.get(card.poi_id)
            window = parse_first_window(cand.opening_hours if cand else None)
            lo = window[0] if window else after_min
            target = max(lo, after_min)
            dur = int(card.duration_minutes or 60)
            # nudge right past any overlapping barrier
            for _ in range(len(barriers) + 1):
                clash = next(
                    (b for b in barriers if target < b[1] and target + dur > b[0]),
                    None,
                )
                if clash is None:
                    return target
                target = clash[1] + (30 if (card.category or "") != "food" else 0)
            return target

        prev = None
        prev_end = 8 * 60 + 30
        if day.day == 1 and day1_floor:
            prev_end = max(prev_end, day1_floor)
        # R9-2：中途转移日——到达日地板（到达时刻+模式缓冲）/离开日顶盖
        # （C-05 同源），压实拉左不得越过
        if day.day == arrival_day_floor[0]:
            prev_end = max(prev_end, arrival_day_floor[1])
        dep_cap = departure_day_cap.get(day.day)
        for card in sorted(timed, key=_m):
            if card in movable:
                gap = _taxi_gap(prev, card) if prev is not None else 0
                target = _earliest(card, prev_end + gap if prev else prev_end, prev)
                if dep_cap is not None:
                    dur = int(card.duration_minutes or 60)
                    target = min(target, max(8 * 60 + 30, dep_cap - dur))
                if target < _m(card):
                    _set(card, target, int(card.duration_minutes or 60))
            prev = card
            prev_end = max(prev_end, _m(card) + int(card.duration_minutes or 60))
    return plan


def _hhmm_of(item) -> int:
    return item.start_time.hour * 60 + item.start_time.minute


def _end_hhmm_of(item) -> int:
    end = item.end_time or item.start_time
    return end.hour * 60 + end.minute


def _set_hhmm(card, start: int, dur: int) -> None:
    from datetime import time as _time

    card.start_time = _time(start // 60 % 24, start % 60)
    card.end_time = _time((start + dur) // 60 % 24, (start + dur) % 60)


def _is_morning_card(item) -> bool:
    return str(getattr(item, "item_id", "") or "").startswith("hotel-morning")


def reseat_cards_inside_transfer_window(plan: ItineraryPlan) -> list[str]:
    """铁律 4 窗口让位（R87）：落在上午城际腿禁窗（腿始−90 ~ 腿末+90，
    rules._check_transfer_buffer 同口径）内的卡重排——酒店晨卡钳回腿前
    （「从酒店出发」语义上在腿前），其余卡（含钉卡）改到腿末+90 落地后，
    均留披露。钉卡让位依据=「钉住是别让引擎随便挪我，不是允许物理不可行」
    （agent.plan._ripple_after_duration 同原则）：人还在城际腿上，窗口内的
    时刻不是用户真实意思（钉时刻多为上一版盘面的残值）。

    只处理上午去程腿（<12:00）；傍晚返程腿的离城侧由 C-05 顶盖保证，
    不在此回拉（回拉会撞前面的卡）。幂等：窗口内无卡即零动作。
    装配（push_after_intercity）与 GET 读闸共用本函数。"""
    from ...itinerary.models import INTERCITY_BUFFER_MINUTES

    notes: list[str] = []
    for day in plan.days:
        xfer = next(
            (
                i
                for i in day.items
                if isinstance(i, TransferItem)
                and str(i.item_id or "").startswith("xfer-")
                and i.start_time is not None
            ),
            None,
        )
        if xfer is None or _hhmm_of(xfer) >= 12 * 60:
            continue
        tr_start = _hhmm_of(xfer)
        floor = tr_start + int(xfer.duration_minutes or 120) + INTERCITY_BUFFER_MINUTES
        for card in day.items:
            if not isinstance(card, VisitItem) or card.start_time is None:
                continue
            vs, ve = _hhmm_of(card), _end_hhmm_of(card)
            if not (vs < floor and ve > tr_start - INTERCITY_BUFFER_MINUTES):
                continue  # 铁律 4 合法：腿前收工或落地后开工
            dur = int(card.duration_minutes or (ve - vs) or 60)
            if _is_morning_card(card):
                new_start = max(0, tr_start - INTERCITY_BUFFER_MINUTES - dur)
                if new_start == vs:
                    continue
                _set_hhmm(card, new_start, dur)
                notes.append(
                    f"第{day.day}天「{card.name}」与城际腿"
                    f"{xfer.from_city}→{xfer.to_city}衔接缓冲不足，"
                    f"已调整到腿前 {new_start // 60:02d}:{new_start % 60:02d}"
                )
                continue
            _set_hhmm(card, floor, dur)
            notes.append(
                f"第{day.day}天「{card.name}」原时刻在抵达{xfer.to_city}之前"
                f"（腿窗内），已改为落地后 {floor // 60:02d}:{floor % 60:02d} 起"
            )
    return notes


def push_after_intercity(plan: ItineraryPlan) -> ItineraryPlan:
    """R13o①：城际腿屏障日的右推级联——compact_days 只向左压实不推右，
    而城际卡是装配期新增屏障（引擎解不知道它），腿到时刻前开工的卡要
    顺次右推保序。幂等：卡已在腿后即零位移。

    R87 三处类级修正（此前装配出口必带铁律 4/7 硬伤）：
    ①首卡地板 30 → INTERCITY_BUFFER_MINUTES（90，铁律 4 口径——30 地板
      推出来的首卡必吃「衔接缓冲不足 90 分钟」）；
    ②连续被推卡之间按 travel_gap_needed 保腿（旧游标 cursor=cur+dur
      打包=两两 0 分钟贴排，铁律 7 必违规）；
    ③酒店晨卡不进右推游标——晨卡由 reseat_cards_inside_transfer_window
      钳在腿前（旧口径把晨卡推过腿=晨卡铁律 4 违规）；窗口内钉卡同函数
      落地重排（旧口径「钉住不推」把物理不可行时刻原样交付）。"""
    from ...itinerary.models import INTERCITY_BUFFER_MINUTES
    from ...itinerary.rules import travel_gap_needed

    reseat_notes = reseat_cards_inside_transfer_window(plan)
    for day in plan.days:
        if not day.items:
            continue
        # 晨卡可与腿同刻（attach_meal_cards 按 start+id 排序可能把
        # hotel-morning 排在 xfer 前）——扫首个城际腿，不认 items[0]。
        xfer = next(
            (
                i
                for i in day.items
                if isinstance(i, TransferItem)
                and str(i.item_id or "").startswith("xfer-")
            ),
            None,
        )
        if xfer is None:
            continue
        # 2026-11-22 返程腿（傍晚出发）不右推：右推级联是去程腿语义
        # （卡推到「到达之后」）；返程腿是「白天游玩 + 傍晚回城」——
        # 把全天卡推到 19:30 之后 = 返程日全灭（闭合返程顶盖 C-05 已
        # 保证模型卡在腿前收尾，无需推）。
        if _hhmm_of(xfer) >= 12 * 60:
            continue
        arrive = _hhmm_of(xfer) + int(xfer.duration_minutes or 120)
        cursor = arrive + INTERCITY_BUFFER_MINUTES
        prev_placed: VisitItem | None = None
        for card in day.items:
            if card is xfer:
                continue
            if not isinstance(card, VisitItem) or card.start_time is None:
                continue
            if _is_morning_card(card):
                continue  # 晨卡已在 reseat 钳到腿前，不进右推游标
            dur = int(card.duration_minutes or 60)
            cur = _hhmm_of(card)
            if getattr(card, "pinned", False):
                # 钉卡（reseat 后仍在腿后）不挪，只推进游标（铁律 19）。
                cursor = max(cursor, cur + dur)
                prev_placed = card
                continue
            gap = 0
            if prev_placed is not None:
                _g = travel_gap_needed(prev_placed, card)
                gap = int(_g) if _g else 0
            target = max(cur, cursor + gap if prev_placed is not None else cursor)
            if target > cur:
                _set_hhmm(card, target, dur)
                cur = target
            cursor = max(cursor, cur + dur)
            prev_placed = card
    if reseat_notes:
        plan.assumptions = list(getattr(plan, "assumptions", []) or []) + reseat_notes
    return plan


def _capacity_site_rank(item: VisitItem) -> int:
    """容量删除序：site_rank 越大越先删；无秩按最不重要档。"""
    try:
        rank = int(getattr(item, "site_rank", None))
    except (TypeError, ValueError):
        rank = None
    return 50 if rank is None else rank


def _capacity_still_over_soft_after(
    day: DayPlan, soft: int, victims: list[VisitItem]
) -> bool:
    """R91：模拟删 victims 后，剩余时间轴是否仍会越过软线。

    复用 enforce_travel_gaps 的口径：只对「会被顺延的非保护卡」做
    单遍前移模拟；钉住/保护/餐酒/交通不动，避免把不会移动的卡也
    推进越线判断。
    """
    victim_ids = {id(i) for i in victims}
    remaining = [
        i
        for i in day.items
        if isinstance(i, VisitItem)
        and i.start_time is not None
        and i.end_time is not None
        and not _is_night_card(i)
        and id(i) not in victim_ids
    ]
    if not remaining:
        return False
    movable = [
        i
        for i in remaining
        if not (
            i.pinned
            or i.created
            or i.curated
            or getattr(i, "fixed_sessions", None)
            or (i.category or "") in ("food", "hotel", "transport", "transfer")
        )
    ]
    movable_ids = {id(i) for i in movable}
    simulated = []
    sight_end = 0
    for item in sorted(remaining, key=lambda i: (_hhmm_of(i), _end_hhmm_of(i))):
        start = _hhmm_of(item)
        end = _end_hhmm_of(item)
        dur = int(item.duration_minutes or 0) or max(0, end - start)
        if id(item) in movable_ids:
            prev_end = simulated[-1][1] if simulated else None
            if prev_end is not None:
                start = max(start, prev_end)
                end = start + dur
        simulated.append((start, end))
        # 餐/酒/交通不可删，其收尾越线由餐卡挪位/披露闸处理——不得靠删
        # 光当天合规观光卡（含必去）去追一个永远追不到的收尾线（R95）。
        if (item.category or "") not in ("food", "hotel", "transport", "transfer"):
            sight_end = max(sight_end, end)
    return sight_end > soft


def _plan_capacity_removals(
    day: DayPlan,
    soft: int,
    priority_order: list[str] | None = None,
    wish_names: list[str] | None = None,
) -> list[VisitItem]:
    """R91：先算完整删除集合，不做真实重排。

    只用当前时间轴做低优先级前缀模拟，直到模拟收口后末日不超 soft。
    返回的集合一次删除；调用方之后只做一次既有顺延/重排。钉住、场次
    锚、created/curated、餐酒、酒店和交通不进池；必去最后才进池，且
    被删必报。

    删序（2026-12-13 用户令「KEEP SITES IN SEQUENCE OF MANUAL DEFINED
    SITE (MUST GO, wish list), then HIGH PRIORITY SITE AND REMOVE LOW
    PRIORITY SITE」+ 纠正「东方明珠不是必去，只有手动输入/手动链接的
    站点才是必去/心愿」）：``priority_order`` 给定时分档删除——未点名
    非必去填充先删 → 心愿档（``wish_names`` 命中者，含被吸收的心愿行）
    按手排序倒序清 → 真必去档按手排序倒序删（行尾先、行首 #1 最后）→
    未点名但卡面 must 的最后。同档内仍按 site_rank 降序/晚卡优先做
    tie-break，site_rank 不得越过档位与手排序插队。未给序时沿用旧
    口径（必去最后、site_rank 降序）。

    名录本体（site_rank ≤ 10 的真实观光件，兵马俑/故宫/颐和园级）：
    无手排序时不进池——「再怎么删也不会删它」（2026-11-22 用户令，
    判据唯一真值源 itinerary.hotfix_1117._is_landmark）；**给手排序时
    手排序压过本体保护**（2026-12-13 用户确认：手选 #1 上海中心大厦
    大于默认本体东方明珠）——本体改按其手排位置入池排队：手排靠前
    仍最后被删，手排靠后先删；未点名本体与未点名填充同档，由
    site_rank 只做同档 tie-break。溢出由不可挪卡造成时宁可返回空集
    交校验器诚实点名，也不拿无序时的本体当容量弃子（it-21181bbed06d
    西安盘丢兵马俑的形态）。"""
    timed = [
        i
        for i in day.items
        if isinstance(i, VisitItem)
        and i.start_time is not None
        and i.end_time is not None
        and not _is_night_card(i)
    ]
    if not timed:
        return []

    ordered_names = [
        str(n or "").strip() for n in (priority_order or []) if str(n or "").strip()
    ]

    def protected(item: VisitItem) -> bool:
        return bool(
            item.pinned
            or item.created
            or item.curated
            or getattr(item, "fixed_sessions", None)
            or (item.category or "") in ("food", "hotel", "transport", "transfer")
            # 名录本体只在无手排序时绝对保护；给了手排序，手排序压过
            # 本体保护（2026-12-13 用户确认），本体按手排位置排队。
            or (not ordered_names and _is_landmark(item))
        )

    pool = [i for i in timed if not protected(i) and int(i.duration_minutes or 0) > 0]
    if not pool or max(_end_hhmm_of(i) for i in pool) <= soft:
        return []
    if ordered_names:
        from ...itinerary.request_coverage import _name_matches

        def _manual_index(item: VisitItem) -> int | None:
            for idx, wanted in enumerate(ordered_names):
                if _name_matches(wanted, item.name, getattr(item, "name_en", None)):
                    return idx
            return None

        wish_set = {
            str(n or "").strip() for n in (wish_names or []) if str(n or "").strip()
        }
        wish_idx = {idx for idx, name in enumerate(ordered_names) if name in wish_set}

        def _victim_key(i: VisitItem):
            idx = _manual_index(i)
            if idx is None:
                # 未点名：非必去填充最先删，未点名必去最后删。
                tier = 3 if getattr(i, "must", False) else 0
                idx_key = 0
            elif idx in wish_idx:
                # 心愿档先清（档内行尾先删）——东方明珠在此档，非必去。
                tier = 1
                idx_key = -idx
            else:
                # 真必去档：已点名按行序倒序，行首 #1 最后删。
                tier = 2
                idx_key = -idx
            return (
                tier,
                idx_key,
                -_capacity_site_rank(i),
                -_end_hhmm_of(i),
                str(i.item_id or i.name),
            )

        pool.sort(key=_victim_key)
    else:
        # 非必去按名录秩降序（40/其它→30/5A→20→10→0）；同秩先删更晚卡
        # （兼容既有「顺延溢出的晚场可选卡让位」）；必去整体放最后。
        pool.sort(
            key=lambda i: (
                1 if getattr(i, "must", False) else 0,
                -_capacity_site_rank(i),
                -_end_hhmm_of(i),
                str(i.item_id or i.name),
            )
        )

    victims: list[VisitItem] = []
    saved = 0
    for item in pool:
        victims.append(item)
        saved += int(item.duration_minutes or 0)
        # 预计算一次带走「删后仍越线」所需集合：删掉当前这张后，剩余
        # 时间轴若仍会越过软线，就继续删下一张低优卡。
        if not _capacity_still_over_soft_after(day, soft, victims):
            break
    return victims


def enforce_travel_gaps(
    plan: ItineraryPlan,
    priority_order: list[str] | None = None,
    wish_names: list[str] | None = None,
) -> list[str]:
    """R87 装配出口铁律 7 收口：与 rules.travel_gap_violations 逐对同口径
    （同一条 travel_gap_needed 腿公式、同样的透明/断链语义），把间隔不足
    的卡顺延到合法位置——装配链（attach_meal_cards 贴缝插餐、push 游标、
    模型分钟级漂移）造成的 0 分钟贴排在此归零，不再靠读闸/校验披露兜底。

    语义：
    * 前向单遍=级联：被推移的卡后续按「不早于原时刻、不早于前件尾+腿」
      最小重排；无坐标非换乘卡（餐占位等）与校验器同口径断链（不卡腿）。
    * 用户手钉/场次锚不挪（铁律 19）——挪不动就整日回滚，把违规留给
      校验器诚实点名（不制造更差的时刻表）。
    * 日终：容量让位按 ``priority_order``（用户手排清单序，2026-12-13）
      删低优先点（见 ``_plan_capacity_removals``）；无序时可选卡（非必去/
      非钉/非餐酒/无场次）顶过日终软线让位留痕；
      必去/餐/酒店可顺延到硬顶，再超=整日回滚。观光卡之软/硬线同源
      sightseeing_day_end_cap（21:00 日终）：顺延不得把观光卡推过 21:00，
      否则「必去整日回滚 / 可选让位」闭环——不交付 21:00 之后的假行程；
      演出（cap=None）走原有口径。
    * 改动后夜卡按「末件尾+30」重贴（_clamp_chain_gaps 同口径）。
    幂等：间隔已合法即零动作。"""
    from ...itinerary.rules import (
        gap_point,
        morning_hotel_missing_gap,
        travel_gap_needed,
    )
    from ...itinerary.solver import sightseeing_day_end_cap

    notes: list[str] = []
    day_end_soft = 21 * 60 + 30
    day_end_hard = 23 * 60
    for day in plan.days:
        # R91：容量删除先算集合、一次删除；随后的单遍顺延是唯一重排。
        capacity_notes: list[str] = []
        victims = _plan_capacity_removals(day, 21 * 60 + 30, priority_order, wish_names)
        if victims:
            for victim in victims:
                day.items.remove(victim)
                plan.unplaced.append(
                    UnplacedCandidate(
                        name=str(victim.name or victim.item_id),
                        poi_id=getattr(victim, "poi_id", None),
                        category=getattr(victim, "category", None),
                        duration_minutes=int(victim.duration_minutes or 0),
                        location=getattr(victim, "location", None),
                        city=getattr(victim, "city", None),
                        day_hint=day.day,
                        best_visit_time=getattr(victim, "best_visit_time", None),
                        opening_hours=getattr(victim, "opening_hours", None),
                        must=bool(getattr(victim, "must", False)),
                        # 落选原因给用户看的真人口径，绝不把内部码「capacity」
                        # 当文案端出去（2026-12-13 it-ecb072686a07 实录）。
                        reason=render_reason(
                            "day_capacity_conflict",
                            get_lang(),
                            name=str(victim.name or victim.item_id),
                        ),
                    )
                )
                if getattr(victim, "must", False):
                    name = str(victim.name or victim.item_id)
                    if name not in plan.unarranged_musts:
                        plan.unarranged_musts.append(name)
            shown = "、".join(str(v.name or v.item_id) for v in victims[:3])
            capacity_notes.append(
                L(
                    f"第{day.day}天容量超出，{shown} 已让位删除"
                    + (f" 等 {len(victims)} 处" if len(victims) > 3 else ""),
                    f"Day {day.day} exceeded capacity; {shown} yielded"
                    + (f" and {len(victims) - 3} more" if len(victims) > 3 else ""),
                )
            )
            plan.assumptions = (
                list(getattr(plan, "assumptions", []) or []) + capacity_notes
            )

        timed = [
            i
            for i in day.items
            if isinstance(i, VisitItem)
            and i.start_time is not None
            and i.end_time is not None
        ]
        timed.sort(key=lambda i: (i.start_time, i.end_time))
        notes.extend(capacity_notes)
        orig = {id(i): (i.start_time, i.end_time) for i in timed}
        dropped: list = []
        # (zh 名, en 名) 双份：顺延披露要跟请求语言（EN 会话不能吐中文）。
        moved: list[tuple[str, str]] = []
        aborted = False
        # 酒店信息缺失晨卡出发腿（legs._attach_hotel_gap_legs 同口径）：
        # 晨卡无真坐标、未挂班次链 → 出发腿按「最多约 1 小时」上限计入
        # 排期——首站不得早于「离店时刻 + 该上限分钟」，不能显示 1 小时
        # 车程却仍排在离店 +0。pending 跨过无坐标渲染卡，到首个真落点生效。
        pending_morning_missing: tuple[VisitItem, int] | None = None

        def _revert() -> None:
            for it in timed:
                if id(it) in orig:
                    it.start_time, it.end_time = orig[id(it)]
            for it in dropped:
                if it not in day.items:
                    day.items.append(it)
            dropped.clear()

        last_real: VisitItem | None = None  # 校验器同口径：上一张已定位卡
        for cur in timed:
            cat = cur.category or ""
            if cat in ("transfer", "transport"):
                continue  # 合成接驳卡透明（R38 口径）：不挪、不断链
            dur = (
                int(cur.duration_minutes or 0)
                or max(0, _end_hhmm_of(cur) - _hhmm_of(cur))
                or 60
            )
            # 铁律 7 只看「已定位卡链」：与 travel_gap_violations 同口径，
            # 无坐标非换乘卡（餐占位等）断链后不再把它的收尾当作下一张
            # 已定位卡的开工下限。旧口径带 any_prev_end（全卡最大收尾），
            # 会把引擎刻意嵌套/并窗的餐卡与景点按「重叠」硬推开——keep/
            # both（R39c 引擎盘）交付时刻被重排、嵌套午饭被顶出宿主窗
            # （2026-12-05 收口前置后暴露）。
            required = 0
            cur_pt = gap_point(cur)
            if cur_pt is not None and last_real is not None:
                _g = travel_gap_needed(last_real, cur)
                if _g:
                    required = max(required, _end_hhmm_of(last_real) + int(_g))
            if pending_morning_missing is not None and (
                cur.location is not None
                or getattr(cur, "anchor_location", None) is not None
            ):
                _pm_morning, _pm_gap = pending_morning_missing
                # 离店时刻 + 1h 上限车程 → 首站不早于此（8:30 + 60 = 9:30）
                required = max(required, _hhmm_of(_pm_morning) + int(_pm_gap))
                pending_morning_missing = None
            # 观光最晚开场闸（2026-12-09 拍板，12-10 明确为开场时刻）：顺延/
            # 吸附不得把日间观光卡推到 21:00 后才开场（20:30 开场玩到 22:00
            # 合法；it-579aa0f54e9c Day8 M50 21:37 属 21:00 后开场）：可选卡让位、
            # 保护卡（必去/钉/场次）整日回滚。cap=None 走原有 21:30 软线+23:00 硬顶。
            cap = sightseeing_day_end_cap(cur)
            if _hhmm_of(cur) < required:
                if (
                    cur.pinned
                    and not getattr(cur, "must", False)
                    and not getattr(cur, "soft_pin", False)
                ) or getattr(cur, "fixed_sessions", None):
                    aborted = True  # 钉/场次锚不挪——整日回滚，交校验点名
                    break
                show_sessions = _show_session_anchor_starts(cur)
                new_start: int | None = None
                if show_sessions:
                    # 演出场次锚（R?-演出真场次不让位）：演出必须落真场次点
                    # ——场次信息在场（opening_hours「约11:00/14:00/17:00」/
                    # 以当日公告为准）时，车程顺延不得把演出顶到非场次时刻
                    # （实录《秦俑情》11/14/17 被顺延到 16:24）。改吸附到
                    # >=required 的下一个真场次；无可行场次=整日回滚保留原
                    # 场次点，交校验器诚实点名车程冲突，不制造更差的时刻表。
                    snap = next((s for s in show_sessions if s >= required), None)
                    if snap is None or snap + dur > day_end_hard:
                        aborted = True
                        break
                    new_start = snap
                else:
                    new_start = required
                if new_start is not None and cap is not None and new_start >= cap:
                    # 顺延/吸附后仍超最晚开场闸：可选卡让位退场，保护卡整日回滚
                    # （保留原合法时刻，交校验器诚实点名——不交付 21:00 之后
                    # 才开场的假行程）。演出（cap=None）不在此分支。
                    if (
                        getattr(cur, "must", False)
                        or cur.pinned
                        or getattr(cur, "fixed_sessions", None)
                        or _is_landmark(cur)  # 名录本体：不删，整日回滚交校验点名
                    ):
                        aborted = True
                        break
                    day.items.remove(cur)
                    dropped.append(cur)
                    notes.append(
                        f"第{day.day}天「{cur.name}」按车程间隔顺延后超出"
                        "21:00 最晚开场，已让位"
                    )
                    continue  # 不更新链（视同此卡不存在）
                if new_start is not None:
                    _set_hhmm(cur, new_start, dur)
                    moved.append(
                        (
                            str(cur.name or cur.item_id),
                            str(getattr(cur, "name_en", "") or cur.name or cur.item_id),
                        )
                    )
            end = _hhmm_of(cur) + dur
            orig_start = orig[id(cur)][0].hour * 60 + orig[id(cur)][0].minute
            if cap is None and end > day_end_soft and _hhmm_of(cur) != orig_start:
                # 被本 pass 推过日终软线：可选卡让位，保护卡走硬顶
                if (
                    not getattr(cur, "must", False)
                    and not cur.pinned
                    and not getattr(cur, "fixed_sessions", None)
                    and not _is_landmark(cur)  # 名录本体不当可选卡让位
                    and cat not in ("food", "hotel")
                ):
                    day.items.remove(cur)
                    dropped.append(cur)
                    notes.append(
                        f"第{day.day}天「{cur.name}」按车程间隔顺延后超出"
                        "日终 21:30，已让位"
                    )
                    continue  # 不更新链（视同此卡不存在）
                if end > day_end_hard:
                    aborted = True
                    break
            if cur_pt is not None:
                last_real = cur
            else:
                last_real = None
            # 当前卡是酒店信息缺失的晨卡 → 为后续首个真落点挂上 1h 上限腿
            _pm = morning_hotel_missing_gap(day.items, cur)
            pending_morning_missing = (
                (cur, _pm) if _pm is not None else pending_morning_missing
            )
        if aborted:
            _revert()
            continue
        if not moved and not dropped:
            continue
        # 夜卡按「末件尾 +30」重贴，但**只往后、不往前**（2026-12-05 实报：
        # Day2 末件收在 13:54 时，无条件重贴把「回酒店·夜间休息」拽到
        # 14:24——白天就标夜宿）。末件晚于夜卡才顺延；夜卡本就够晚则原样。
        rests = [
            i
            for i in timed
            if all(i is not d for d in dropped) and not _is_night_card(i)
        ]
        last_end = max((_end_hhmm_of(i) for i in rests), default=None)
        if last_end is not None:
            for card in timed:
                if any(card is d for d in dropped) or not _is_night_card(card):
                    continue
                target = min(last_end + 30, day_end_hard)
                if target > _hhmm_of(card):
                    _set_hhmm(card, target, 60)
        shown_zh = "、".join(n for n, _ in moved[:3])
        shown_en = ", ".join(n for _, n in moved[:3])
        rest = len(moved) - 1
        notes.append(
            L(
                f"第{day.day}天 {shown_zh} 等 {len(moved)} 处已按车程间隔顺延",
                f"Day {day.day}: {shown_en} and {rest} more shifted to keep travel legs"
                if rest > 0
                else f"Day {day.day}: {shown_en} shifted to keep travel legs",
            )
            if moved
            else L(
                f"第{day.day}天 {len(dropped)} 张卡按车程间隔收口",
                f"Day {day.day}: {len(dropped)} card(s) trimmed to keep travel legs",
            )
        )
    # 容量撤下/日终让位直删站点卡后，级联清掉挂在被删宿主上的接驳渲染卡
    # （R93 同口径终闸：幂等、O(n)，跨天孤儿一并收口）。
    from ...itinerary.pipeline import drop_orphan_render_cards

    drop_orphan_render_cards(plan)
    return notes


def _is_night_card(item) -> bool:
    return str(getattr(item, "item_id", "") or "").startswith("hotel-night")


def _show_session_anchor_starts(item) -> list[int]:
    """演出场次锚分钟表（唯一真值源 itinerary.solver.effective_show_sessions）：

    演出条目（best_visit_time=show 或 category=entertainment，与 solver._is_show
    同口径）且带真场次（opening_hours「约11:00/14:00/17:00」/「xx:xx场」）或
    「以当日公告/现场为准」回落默认晚场 → 当日场次起点升序表；用户自钉
    （pinned）不参与（铁律 19 由上方钉住分支管）；非演出/无场次回 []。

    车程顺延（enforce_travel_gaps）据此把演出吸附回真场次点，不得把演出顶到
    非场次时刻。
    """
    if getattr(item, "pinned", False):
        return []
    from ...itinerary.solver import _is_show, effective_show_sessions

    if not _is_show(item):
        return []
    return effective_show_sessions(
        getattr(item, "best_visit_time", None),
        getattr(item, "opening_hours", None),
    )


def _apply_flag_anchors(days, snapshot: "FactSnapshot") -> None:
    """R18（2026-11-22 用户令「不可能没有升旗时间」）：升旗时刻装配期落硬锚。

    天安门广场（best_visit_time=sunrise）卡的起止由 C-01 等式钉在
    flag_schedule 真值上，但此前**不写 fixed_sessions**——下游所有「升旗锚
    保护」都不认这张卡：摘钉重排（agent/plan.py）、晨卡拉回、重叠推平、
    coverage 自愈全按普通卡处理，卡一挪旗时就没了（legacy 路一直带 fixed，
    所以只有引擎路丢）。这里把同一份真值落成 fixed_sessions，让两道保护
    重新生效：模型侧等式（定时刻）+ 卡上锚（保时刻）。

    只打标不改时刻：时刻归模型管（等式已保证等于真值），装配期再改会让
    已按原时刻排好的后继卡违反转场间隔。幂等；无出发日期/库空 → 不动作。
    """
    from ...flag_schedule import flag_minutes_by_day

    minutes = flag_minutes_by_day(
        getattr(snapshot.request, "start_date", None),
        getattr(snapshot.request, "days", 0),
    )
    if not minutes:
        return
    for day in days:
        flag_min = minutes.get(day.day)
        if not flag_min:
            continue
        anchor = time(flag_min // 60 % 24, flag_min % 60)
        for item in day.items:
            if not isinstance(item, VisitItem):
                continue
            if str(getattr(item, "best_visit_time", "") or "") != "sunrise":
                continue
            if item.fixed_sessions == [anchor]:
                continue
            item.fixed_sessions = [anchor]


_XFER_STRUCT_PREFIXES = ("leg-bridge-", "taxi-board-", "access-", "xfer-")


def _xfer_norm_city(c) -> str:
    return str(c or "").strip().removesuffix("市")


def _city_day_has_content(items, day_no: int, city: str) -> bool:
    """R84：指定城市在指定日是否有「游玩内容」（类级谓词）。

    与 legacy R76 谓词（agent/plan.py ``_city_day_has_content``）同源语义；
    装配层不 import agent/plan（模块边界），此为本层同源实现：非
    TransferItem、非酒店卡、非结构卡（leg-bridge-/taxi-board-/access-/
    xfer- 前缀）且城匹配。酒店卡不算内容——到达城夜卡在转场日恒在场，
    算内容会让午后窗永不触发；结构卡是排程管件不是游玩安排。
    """
    _city = _xfer_norm_city(city)
    if not _city:
        return False
    for x in items or []:
        if isinstance(x, TransferItem):
            continue
        if getattr(x, "day", None) != day_no:
            continue
        if str(getattr(x, "category", "") or "") == "hotel":
            continue
        iid = str(getattr(x, "item_id", "") or "")
        if iid.startswith(_XFER_STRUCT_PREFIXES):
            continue
        if _xfer_norm_city(getattr(x, "city", "")) != _city:
            continue
        return True
    return False


def _xfer_depart_minutes(items, day_no: int, from_city: str, to_city: str) -> int:
    """R84：城际腿出发时刻的内容感知窗（R76 语义移植到引擎装配层）。

    到达城当日有游玩内容 → 8:30 上午班（整天归到达城，DAY_START_MINUTES
    同值）；仅出发城有内容 → 17:00 午后窗（原城留守白天、傍晚进城，与
    legacy 午后窗及闭合返程腿同口径）；两城皆无 → 8:30。出腿时先验形状
    （R76 同哲学）；下游 push_after_intercity 对 ≥12:00 的腿自动不右推，
    apply_intake_legs 后跑仍保用户班次权威；闭合返程腿（17:00）不在此。
    """
    if _city_day_has_content(items, day_no, to_city):
        return 8 * 60 + 30
    if _city_day_has_content(items, day_no, from_city):
        return 17 * 60
    return 8 * 60 + 30


def _leg_override(snapshot, from_city: str, to_city: str) -> dict:
    """R84：查 per-leg 手动改乘权威（OD 键，去「市」归一；快照内为可哈希
    元组编码）。无记录 → 空 dict。"""
    key = "%s>%s" % (_xfer_norm_city(from_city), _xfer_norm_city(to_city))
    for _k, _pairs in getattr(snapshot, "leg_overrides", ()) or ():
        if _k == key:
            return dict(_pairs)
    return {}


def _apply_leg_override(snapshot, leg) -> None:
    """R84：session 级手动改乘权威应用到新建城际腿（铁律19 用户权威跨
    replan 存活）——mode 改写则时长按拍板口径重算（train 120/flight 150）
    并同步 end_time；班次号按腿别落 train_no/flight_no。"""
    ov = _leg_override(snapshot, leg.from_city, leg.to_city)
    if not ov:
        return
    _m = str(ov.get("mode") or "").strip()
    if _m in ("train", "flight") and _m != leg.mode:
        leg.mode = _m
        leg.duration_minutes = 150 if _m == "flight" else 120
        if leg.start_time is not None:
            _s = leg.start_time.hour * 60 + leg.start_time.minute
            leg.end_time = _hhmm(_s + int(leg.duration_minutes))
    _no = str(ov.get("number") or "").strip()
    if _no:
        if leg.mode == "flight":
            leg.flight_no = _no
        else:
            leg.train_no = _no


def materialize_plan(
    solution: "Solution",
    snapshot: "FactSnapshot",
    *,
    itinerary_id: Optional[str] = None,
) -> ItineraryPlan:
    """Base cards + access fields + outbound/return cards + unplaced (F-30)."""
    cand_by_cid = {c.cid: c for c in snapshot.candidates}
    legs_by_cid_day = {
        (leg.get("cid"), leg.get("day")): leg for leg in solution.access_legs
    }
    days = []
    seq = 0

    def next_id() -> str:
        nonlocal seq
        seq += 1
        return "v%d" % seq

    # R8-S2b 餐类必去：真餐厅已顶餐卡（命名卡）——访视渲染去重
    bound_render = {
        (m.get("bound_cid"), int(m.get("day") or 0))
        for m in getattr(solution, "meal_anchors", ()) or ()
        if m.get("bound_cid")
    }
    for day_no in range(1, snapshot.request.days + 1):
        items: list[VisitItem] = []
        day_outbounds: list[tuple[int, int]] = []
        day_items = [it for it in solution.items if it.day == day_no]
        day_items.sort(key=lambda it: (it.start_min, it.cid))
        for sol_item in day_items:
            cand = cand_by_cid.get(sol_item.cid)
            if cand is None:
                continue
            if (sol_item.cid, day_no) in bound_render:
                continue
            leg = legs_by_cid_day.get((sol_item.cid, day_no))
            card = VisitItem(
                item_id=next_id(),
                name=cand.name,
                poi_id=cand.poi_id,
                category=cand.category,
                city=cand.city or _base_city(snapshot, day_no),
                location=_location(cand),
                opening_hours=cand.opening_hours,
                # R28：地址/双语地址随候选——card 此前全缺，前端
                # `it.address ? "📍 " + ...` 判空直接不画地址行。
                address=getattr(cand, "address", None),
                address_en=getattr(cand, "address_en", None),
                day=day_no,
                start_time=_hhmm(sol_item.start_min),
                end_time=_hhmm(sol_item.end_min),
                duration_minutes=sol_item.end_min - sol_item.start_min,
                pinned=bool(sol_item.pinned),  # F-20/F-51: 铁律 19 豁免面
                # R12-F（2026-11-19 用户令「查有多少应该起作用但没起
                # 作用的」）：引擎必去卡打 must 标——legacy 全链判定
                # （hotfix 让位/降级/铁律 19/占位识别）此前对引擎卡
                # 全盲（live 实锤：天坛被剥成想去而景山不让位）。
                must=(cand.kind == "requested"),
                synthetic=False,
                # R6: 打分器/审计的大点豁免与免检口径需要与模型同源——
                # tier 与 best_visit_time 必须随卡（此前只给了 unplaced 行）
                tier=getattr(cand, "tier", None),
                # R95（2026-12-11 it-21181bbed06d 西安盘丢兵马俑）：名录秩必须
                # 随卡。引擎候选本就带 site_rank（live._row_site_rank /
                # wish_seed.catalog_rank 同口径），但物化此前只透传 tier——卡
                # 上 site_rank 恒 None，容量让位把 UNESCO 本体当「无秩=最不
                # 重要」先删，`_is_landmark` 也永远判不出本体。legacy 通道早
                # 已透传（plan._site_rank），这里是引擎通道的唯一缺口。
                site_rank=getattr(cand, "site_rank", None),
                best_visit_time=getattr(cand, "best_visit_time", None),
            )
            # R13o④（R13n 审计「切换后失效了」）：预约提示/购票链接随卡
            # ——legacy 卡从 poi 行带 reservation_hint/booking_url/website，
            # 引擎卡此前全缺=前端所有观光卡显示「预约信息无」。字段随
            # 候选（live 缝盖，含别名兜底的全列行）。
            card.reservation_hint = getattr(cand, "reservation_hint", None)
            card.booking_url = getattr(cand, "booking_url", None)
            card.website = getattr(cand, "website", None)
            if leg is not None:
                # card == leg: the same F-14 interval the model constrained.
                profile = next(
                    (
                        p
                        for p in snapshot.access_profiles
                        if p.to_poi in (cand.poi_id, cand.cid)
                    ),
                    None,
                )
                if profile is not None:  # F-30 fare/service attach
                    card.access_fare_text = profile.fare_text
                    card.access_service_name = profile.service_name or profile.operator
                    # R13m：真实 mode + 班次窗口盖卡（legacy
                    # poi_access.attach_access 同口径）——access_mode 此前
                    # 恒为字面量 "access"，rules._access_profile 的
                    # SCHEDULED_ACCESS_MODES 门不认 → access_breakdown 恒
                    # None → 引擎计划班次块/回城三段/班次 chips 全不渲染、
                    # 点选返程 422 no_return_leg。display 链从卡上字段点亮。
                    card.access_mode = profile.mode or "shuttle"
                    card.access_operator = profile.operator
                    card.access_boarding_stop = profile.gateway
                    card.access_ride_minutes = int(profile.ride_minutes)
                    card.access_last_mile_minutes = int(profile.last_mile_minutes or 0)
                    card.access_wait_minutes = int(profile.wait_minutes or 0)
                    card.access_depart_times = list(profile.departures)
                    card.access_return_times = list(profile.returns)
                    card.access_ticket_url = profile.ticket_url
                    card.access_official_url = profile.official_url
                    # R19: chosen buses ride back onto the card so
                    # chips / future edits read one authority (the
                    # mirror of set_access_departure's dual write).
                    if getattr(cand, "chosen_depart", None):
                        card.access_chosen_depart = str(cand.chosen_depart)
                    if getattr(cand, "chosen_return", None):
                        card.access_chosen_return = str(cand.chosen_return)
                    # R15：打车段分钟随卡（档案值，缺省网关打车口径）——
                    # 晨卡离店=班次−打车与去程打车卡共用同源分钟数。
                    card.access_taxi_minutes = (
                        int(getattr(profile, "taxi_minutes", 0) or 0)
                        or DEFAULT_GATEWAY_TAXI_MINUTES
                    )
                    if (
                        profile.boarding_lon is not None
                        and profile.boarding_lat is not None
                    ):
                        card.access_boarding = GeoPoint(
                            lon=float(profile.boarding_lon),
                            lat=float(profile.boarding_lat),
                        )
                else:
                    card.access_mode = "access"
                card.access_service_minutes = leg.get("arrive_poi_min", 0) - leg.get(
                    "depart_min", 0
                )
                card.return_hint = RETURN_HINT["zh"]
                # R13-#3 去程接驳卡（回城卡的镜像，同一 F-14 区间）：市区
                # 乘车点→远郊景点的班次段独立成卡，插在访问卡之前。synthetic
                # transfer + access_mode → compact_days 固定屏障；卡不带坐标
                # → leg_pairs 透明，前站→远郊点的接驳详情链不受影响。
                depart = leg.get("depart_min")
                arrive_poi = leg.get("arrive_poi_min")
                if depart is not None and arrive_poi is not None:
                    gateway = str(leg.get("gateway") or "")
                    ride = int(arrive_poi) - int(depart)
                    if gateway:
                        name = "🚌 去程 · %s → 班车约%d分" % (gateway, ride)
                        name_en = "🚌 Outbound · shuttle from %s (~%d min)" % (
                            gateway,
                            ride,
                        )
                    else:
                        name = "🚌 去程 · 班车约%d分" % ride
                        name_en = "🚌 Outbound shuttle (~%d min)" % ride
                    # R13-#1：同一卡片仅生成一个去程班次——防止重复生成
                    # 检查当天是否已有相同item_id的去程班次
                    existing_outbound = None
                    for item in items:
                        if (
                            getattr(item, "item_id", None)
                            == OUTBOUND_CARD_PREFIX + card.item_id
                            and item.category == "transfer"
                            and "去程" in (getattr(item, "name", "") or "")
                        ):
                            existing_outbound = item
                            break

                    if existing_outbound is None:
                        out = VisitItem(
                            item_id="%s%s" % (OUTBOUND_CARD_PREFIX, card.item_id),
                            name=name,
                            name_en=name_en,
                            category="transfer",
                            city=_base_city(snapshot, day_no),
                            day=day_no,
                            start_time=_hhmm(int(depart)),
                            end_time=_hhmm(int(arrive_poi)),
                            duration_minutes=ride,
                            synthetic=True,
                            access_mode="access",
                            address=gateway or None,
                        )
                        items.append(out)
                        # R15：记下当天去程班次与打车分钟（晨卡离店=班次−打车同源）
                        day_outbounds.append(
                            (
                                int(depart),
                                int(getattr(card, "access_taxi_minutes", 0) or 0)
                                or DEFAULT_GATEWAY_TAXI_MINUTES,
                            )
                        )
                    # else: already has outbound leg, skip creating duplicate
            items.append(card)
            if leg is not None and leg.get("return_depart_min") is not None:
                # R13-#3：同一卡片仅生成一个回城腿——防止重复生成
                # 检查当天是否已有相同item_id的回城腿
                existing_return = None
                for item in items:
                    if (
                        getattr(item, "item_id", None)
                        == RETURN_CARD_PREFIX + card.item_id
                        and item.category == "transfer"
                        and "回城" in (getattr(item, "name", "") or "")
                    ):
                        existing_return = item
                        break

                if existing_return is None:
                    arrive_city = leg.get("arrive_city_min")
                    ret = VisitItem(
                        item_id="%s%s" % (RETURN_CARD_PREFIX, card.item_id),
                        name="回城",
                        name_en="Return to city",
                        category="transfer",
                        city=_base_city(snapshot, day_no),
                        day=day_no,
                        start_time=_hhmm(int(leg["return_depart_min"])),
                        end_time=(
                            _hhmm(int(arrive_city)) if arrive_city is not None else None
                        ),
                        duration_minutes=(
                            int(arrive_city) - int(leg["return_depart_min"])
                            if arrive_city is not None
                            else None
                        ),
                        synthetic=True,
                    )
                    items.append(ret)
        # R13o⑤⑥（R13n 审计）：C-13 酒店锚物化——求解器每天早就算好
        # morning/night 酒店窗（c09 hotel_vars），extract_hotel_anchors 已
        # 带出 solution.hotel_anchors，materialize 此前直接丢弃=引擎计划
        # 零晨卡/零夜卡（2026-11-16 拍板「早晨卡只有出发时间」在响应层
        # _morning_point_cards 收点生效）。
        label = _day_label(items, snapshot, day_no)
        hotel_by_slot = {
            str(h.get("slot")): h
            for h in getattr(solution, "hotel_anchors", ()) or ()
            if int(h.get("day") or 0) == day_no
        }
        if "morning" in hotel_by_slot:
            m = hotel_by_slot["morning"]
            m_start = int(m.get("start_min") or 0)
            m_end = int(m.get("end_min") or 0)
            # R15（2026-11-21 用户令「去程 8:30、出租 16，为什么从酒
            # 酒店出发时 7:15」FIX）：
            # C-13 的晨窗起点是打包窗（ready−60 起），晨卡要显示的却是
            # 「离店时刻」=班次−打车（C-13 ready 同语义）。带去程班次的日子
            # 把晨卡收成离店点卡；打车分钟=档案值（缺省网关口径，与
            # C-06/C-08/C-13 约束同源——去程打车卡同读此值）。R16：离店再减
            # 叫车 15 与强约束缓冲 15（乘车点候车）——去程打车卡跨度=叫车+
            # 车程、卡尾=班次前 15 分。
            if day_outbounds:
                _dep, _taxi = min(day_outbounds, key=lambda p: p[0])
                _ready = (
                    int(_dep)
                    - int(_taxi)
                    - TAXI_HAIL_MINUTES
                    - SHUTTLE_BOARD_BUFFER_MINUTES
                )
                if _ready > 0:
                    m_start = m_end = _ready
            if m_end >= m_start and m_end > 0:
                items.insert(
                    0,
                    VisitItem(
                        item_id="hotel-morning-d%d" % day_no,
                        name="🏨 从酒店出发",
                        name_en="🏨 Depart from hotel",
                        category="hotel",
                        city=label,
                        day=day_no,
                        start_time=_hhmm(m_start),
                        end_time=_hhmm(m_end),
                        duration_minutes=m_end - m_start,
                        # R21b（2026-11-23 用户令「EDIT FUNCTION IS NOT THERE
                        # FOR HOTEL」）：酒店卡是会话实体不是响应副本渲染件
                        # ——synthetic 会让前端隐藏一切编辑入口（✏️/改时/删）。
                        # 锚固定语义由上方 compact fixed 谓词按 category=hotel
                        # 保障，不再借 synthetic。
                        soft_pin=True,
                    ),
                )
        if "night" in hotel_by_slot:
            n = hotel_by_slot["night"]
            n_start = int(n.get("start_min") or 0)
            n_end = int(n.get("end_min") or 0)
            # R13o：夜卡收口 DAY_END（21:30）——C-13 的 night_end 是
            # min(start+60, 23:59)，正常日 21:00-22:00 会吃评分器日终
            # 越界罚（overrun -60/卡，影子 plan_score 门实测漂-60）。
            _day_end = 21 * 60 + 30
            if n_end > _day_end:
                n_end = _day_end
            if n_start >= n_end:
                n_start = max(0, n_end - 30)
            if n_end > n_start:
                items.append(
                    VisitItem(
                        item_id="hotel-night-d%d" % day_no,
                        name="🏨 回酒店·夜间休息",
                        name_en="🏨 Return to hotel for the night",
                        category="hotel",
                        city=label,
                        day=day_no,
                        start_time=_hhmm(n_start),
                        end_time=_hhmm(n_end),
                        duration_minutes=n_end - n_start,
                        # R21b：同晨卡——酒店卡可编辑（R21 拍板），不打 synthetic。
                        soft_pin=True,
                    )
                )
        days.append(DayPlan(day=day_no, base_city=label, items=items))

    # R13o①（R13n 审计最重项）：城际腿卡——引擎从不物化 TransferItem，
    # 跨城行程无车次/航班卡、无订票/改乘按钮（legacy 有）。结构卡：城市序
    # 转场日的日始头卡，方式按距离闸（>600km 航班、≤600km 火车——legacy
    # auto 同口径），时长按拍板「火车 2h/飞机 2.5h」；compact_days 以其为
    # 固定屏障把当天可动卡右推；班次号经既有 /transfers/{item_id}/tno
    # 端点回填真实车次。
    def _city_coord(city: str):
        from app.services.weather_open_meteo import CITY_COORDS

        return CITY_COORDS.get(str(city or "").removesuffix("市"))

    for _i in range(1, len(days)):
        _prev_city = days[_i - 1].base_city
        _cur_city = days[_i].base_city
        if not _prev_city or not _cur_city or _prev_city == _cur_city:
            continue
        if not days[_i].items or isinstance(days[_i].items[0], TransferItem):
            continue
        _mode = "train"
        _minutes = 120
        try:
            from ..inputs.travel import haversine_km

            _a = _city_coord(_prev_city)
            _b = _city_coord(_cur_city)
            if _a and _b:
                # CITY_COORDS 值是 (lat, lon) 元组；haversine_km 收标量。
                _km = haversine_km(_a[1], _a[0], _b[1], _b[0])
                if _km > 600:
                    _mode = "flight"
                    _minutes = 150
        except Exception:  # noqa: BLE001 - 距离判失败退火车口径
            pass
        # R84（R76 语义移植）：内容感知出发窗——到达城当日有内容 8:30
        # 上午班；仅出发城有内容 17:00 午后窗（原城留守、傍晚进城），腿插到
        # 夜卡之前保持列表序≈时间序；两城皆无 8:30。判定跑在物化后的当日
        # 实物卡上（出腿时先验形状）。
        _dep = _xfer_depart_minutes(days[_i].items, days[_i].day, _prev_city, _cur_city)
        _pos = 0
        if _dep >= 12 * 60:
            _pos = len(days[_i].items)
            for _j, _it in enumerate(days[_i].items):
                if str(getattr(_it, "category", "") or "") == "hotel":
                    _pos = _j
                    break
        days[_i].items.insert(
            _pos,
            TransferItem(
                item_id="xfer-d%d" % days[_i].day,
                day=days[_i].day,
                seq=0,
                from_city=_prev_city,
                to_city=_cur_city,
                mode=_mode,
                start_time=_hhmm(_dep),
                end_time=_hhmm(_dep + _minutes),
                duration_minutes=_minutes,
            ),
        )
        # R84：session 级手动改乘权威（mode/班次号）落到新腿。
        _apply_leg_override(snapshot, days[_i].items[_pos])

    # 闭合行程返程腿（2026-11-22，北京→西安→北京 不再回不了家）：城市序
    # 首尾同名时，末日必须有一条尾城→出发城的返程腿。上面的标签扫描只在
    # 「末日标签恰好翻回出发城」时出腿——末日是轻日、多数标签仍停在目的
    # 城时静默漏腿（行程停在西安，用户实报口径）。这里兜底：末日无城际腿
    # 就补一条（傍晚 17:00 窗=legacy 返程窗口径，白天归末位目的地；compact
    # 以其为固定屏障右推当天可动卡）。
    def _norm_city(c: str) -> str:
        return str(c or "").strip().removesuffix("市")

    _req_cities = [c for c in (snapshot.request.cities or ()) if c]
    if len(_req_cities) > 1 and _norm_city(_req_cities[0]) == _norm_city(
        _req_cities[-1]
    ):
        _last_day = days[-1]
        _has_leg = any(isinstance(i, TransferItem) for i in (_last_day.items or []))
        _from_city = _last_day.base_city
        if (
            not _has_leg
            and _from_city
            and _norm_city(_from_city) != _norm_city(_req_cities[0])
        ):
            _ret_mode = "train"
            _ret_minutes = 120
            try:
                from ..inputs.travel import haversine_km

                _a = _city_coord(_from_city)
                _b = _city_coord(_req_cities[0])
                if _a and _b:
                    _km = haversine_km(_a[1], _a[0], _b[1], _b[0])
                    if _km > 600:
                        _ret_mode = "flight"
                        _ret_minutes = 150
            except Exception:  # noqa: BLE001 - 距离判失败退火车口径
                pass
            _ret_dep = 17 * 60  # legacy 返程窗（15:00-21:00）中点口径
            _ret_card = TransferItem(
                item_id="xfer-return-d%d" % _last_day.day,
                day=_last_day.day,
                seq=1,
                from_city=_from_city,
                to_city=_req_cities[0],
                mode=_ret_mode,
                start_time=_hhmm(_ret_dep),
                end_time=_hhmm(_ret_dep + _ret_minutes),
                duration_minutes=_ret_minutes,
            )
            # 返程腿殿后（列表序≈时间序）：白天游玩卡在前，傍晚回城收尾。
            _last_day.items.append(_ret_card)
            # R84：session 级手动改乘权威（mode/班次号）落到返程腿。
            _apply_leg_override(snapshot, _ret_card)

    # R75（2026-12-01 用户实报「上海→杭州 2 天，day1=杭州且全程无去程腿」
    # 线上取证会话 ts-20261201091503192095）：上面的标签扫描从 day2 起——
    # day1 标签≠出发城时（C-17 缺省零约束下目的地可被自由分到 day1），
    # 行程从第一天起就「无来路」：用户第一天人在出发城，盘面却从目的地
    # 开局且永远没有去程城际卡。按同一口径补 day1 去程腿（origin→day1
    # 标签城，日始 8:30 同款）：compact 以其为固定屏障右推当天可动卡，
    # push_after_intercity 同享；用户填了行前班次时 apply_intake_legs
    # 会把真实班次钉到这张腿上（后于本段跑），班次号经
    # /transfers/{item_id}/tno 回填（同 xfer-d%d）。守卫与上方循环同形：
    # 单城 / day1 空盘 / day1 首卡已是腿 / day1 标签=出发城 → 零动作。
    if (
        len(_req_cities) > 1
        and days
        and days[0].items
        and not isinstance(days[0].items[0], TransferItem)
        and days[0].base_city
        and _norm_city(days[0].base_city) != _norm_city(_req_cities[0])
    ):
        _o_from = _norm_city(_req_cities[0])
        _o_to = days[0].base_city
        _o_mode = "train"
        _o_minutes = 120
        try:
            from ..inputs.travel import haversine_km

            _a = _city_coord(_o_from)
            _b = _city_coord(_o_to)
            if _a and _b:
                _km = haversine_km(_a[1], _a[0], _b[1], _b[0])
                if _km > 600:
                    _o_mode = "flight"
                    _o_minutes = 150
        except Exception:  # noqa: BLE001 - 距离判失败退火车口径
            pass
        # R84：与中途腿同口径的内容感知窗（R76 语义移植）。
        _o_dep = _xfer_depart_minutes(days[0].items, days[0].day, _o_from, _o_to)
        _o_pos = 0
        if _o_dep >= 12 * 60:
            _o_pos = len(days[0].items)
            for _j, _it in enumerate(days[0].items):
                if str(getattr(_it, "category", "") or "") == "hotel":
                    _o_pos = _j
                    break
        days[0].items.insert(
            _o_pos,
            TransferItem(
                item_id="xfer-d%d" % days[0].day,
                day=days[0].day,
                seq=0,
                from_city=_o_from,
                to_city=_o_to,
                mode=_o_mode,
                start_time=_hhmm(_o_dep),
                end_time=_hhmm(_o_dep + _o_minutes),
                duration_minutes=_o_minutes,
            ),
        )
        # R84：session 级手动改乘权威（mode/班次号）落到 day1 去程腿。
        _apply_leg_override(snapshot, days[0].items[_o_pos])

    # R17（2026-11-22 用户实录「第四天西安→北京，酒店应该住北京，测试显示
    # 西安」）：夜卡/晨卡城市上面按 `_day_label`（当日多数城）落——跨城日到达
    # 城的卡还没排进来时多数城仍是出发城，夜卡于是写「西安」，次日晨卡继承它
    # 继续错。城际腿卡此刻已插好，按唯一口径（末段到达城优先）把占位酒店卡
    # 的城市拨正（已验证真实酒店不动）。
    apply_stay_cities(days)

    # R18：升旗真值落卡（fixed_sessions + 起止对齐）——必须在计划返回前，
    # assemble 的 compact/右推都以卡上锚为准。
    _apply_flag_anchors(days, snapshot)

    cand_by_rid: dict[str, object] = {}
    for cand in snapshot.candidates:
        if cand.rid and cand.rid not in cand_by_rid:
            cand_by_rid[cand.rid] = cand
    unplaced_rows = []
    for entry in solution.unplaced:
        cand = cand_by_rid.get(str(entry.get("rid") or ""))
        unplaced_rows.append(
            UnplacedCandidate(
                name=str(entry.get("name") or ""),
                name_en=getattr(cand, "name_en", None),
                poi_id=getattr(cand, "poi_id", None),
                category=getattr(cand, "category", None),
                tier=getattr(cand, "tier", None),
                site_rank=getattr(cand, "site_rank", None),
                duration_minutes=getattr(cand, "suggested_duration_min", None),
                # R92：引擎未排候选的夜间语义/坐标/营业窗/城市必须随身——
                # 此前只搬 5 个字段，bvt=evening 的夜游船/外滩落到 unplaced
                # 变成 bvt=None+hours=None+无坐标，legacy 收尾补点把它们
                # 当 16:00 入场闸的白天大点判死，晚间空档反被娱乐件占满。
                location=_location(cand) if cand is not None else None,
                city=getattr(cand, "city", None),
                day_hint=int(entry.get("day_hint") or 0) or None,
                best_visit_time=getattr(cand, "best_visit_time", None),
                opening_hours=getattr(cand, "opening_hours", None),
                must=getattr(cand, "kind", None) == "requested",
                reason=str(entry.get("reason") or ""),
            )
        )
    must_rids = {m.rid: m.name for m in snapshot.request.musts}
    unplaced_rids = {str(entry.get("rid") or "") for entry in solution.unplaced}
    unarranged = [name for rid, name in must_rids.items() if rid in unplaced_rids]

    plan = ItineraryPlan(
        itinerary_id=itinerary_id or ("it-%s" % snapshot_hash(snapshot)[:12]),
        cities=list(snapshot.request.cities),
        days=days,
        unplaced=unplaced_rows,
        unarranged_musts=unarranged,
        start_date=snapshot.request.start_date,
        # C-17 出发城停留回显（2026-11-23 用户实报「起始城天数框生成后恒回 0」）：
        # 引擎窗口语义已吃 origin_days（C-17 shift），但装配没把请求值带回
        # ItineraryPlan——H5 planFormSyncFromPlan 读 plan.origin_days 回填
        # 表单，缺省 0 把用户填的 k 静默抹掉。
        origin_days=getattr(snapshot.request, "origin_days", 0) or 0,
    )
    ensure_unique_item_ids(plan)
    return plan


def assemble(
    solution: "Solution",
    snapshot: "FactSnapshot",
    *,
    lang: str = "zh",
    itinerary_id: Optional[str] = None,
) -> ItineraryPlan:
    """F-30 -> F-31 -> F-32 -> F-33 in order (annotate_legs materialises
    display legs + fares); F-34 projections are derived separately in
    sync.py; F-33 lines also ride on the solution via
    render_disclosures so both langs stay derivable."""
    from .chips import attach_alternatives
    from .disclosures import render_disclosures
    from .meals import attach_meal_cards

    plan = materialize_plan(solution, snapshot, itinerary_id=itinerary_id)
    plan = attach_meal_cards(plan, solution, snapshot)
    # 2026-11-22「fix all」#3：行前班次/时刻落腿（钉腿/合成接驳腿）——
    # 此前引擎按 R11 跳过 legacy _apply_intake_times，班次号/时刻只进
    # C-05 地板顶盖、从不落腿（bug_summary #3 实证）。必须在 compact/
    # push 之前落：钉死的腿时刻=装配屏障（compact 不再拉进旧占位窗）。
    from .intake_legs import apply_intake_legs

    intake_notes = apply_intake_legs(plan, snapshot)
    plan = compact_days(plan, snapshot)
    # R91：普通餐厅后置物化——日期/方向已定、餐槽语境已知后，才按前后
    # 景点与用餐时刻从快照餐厅池选店；景区内嵌餐优先同址且无外部腿。
    from .meal_fill import fill_placeholder_meals

    plan = fill_placeholder_meals(plan, snapshot)
    # R13o①：城际腿屏障日右推（compact 只拉左；腿卡是装配期屏障）。
    plan = push_after_intercity(plan)
    # R87：装配出口铁律 7 收口（attach_meal_cards 贴缝/push 游标/模型
    # 分钟级漂移造成的 0 分钟贴排在此归零，与校验器同一腿公式）。
    # 容量让位守用户手排序（2026-12-13）：快照必去行序 → 心愿行序，与
    # CP-SAT 覆盖层 must_coverage_weights 同源；装配期删点不得反手按
    # site_rank 把 #1 must 挤掉（上海中心大厦案）。
    _req = getattr(snapshot, "request", None)
    _priority_order = [
        str(getattr(r, "name", "") or "").strip()
        for r in list(getattr(_req, "musts", ()) or ())
        + list(getattr(_req, "wishes", ()) or ())
        if str(getattr(r, "name", "") or "").strip()
    ]
    _wish_order = [
        str(getattr(r, "name", "") or "").strip()
        for r in list(getattr(_req, "wishes", ()) or ())
        if str(getattr(r, "name", "") or "").strip()
    ]
    gap_notes = enforce_travel_gaps(plan, _priority_order or None, _wish_order or None)
    # 观光日终闸（2026-12-09）：装配右推（push_after_intercity / reseat）与
    # 顺延/餐卡贴缝都发生在它之后，最终出口再补一道 21:00 日终闸——
    # 收口与交付口径共用 solver.enforce_sightseeing_day_end，不留 >21:00
    # 的观光卡进出站。
    from ...itinerary.solver import enforce_sightseeing_day_end

    day_end_notes = enforce_sightseeing_day_end(plan)
    gap_notes = list(gap_notes) + list(day_end_notes)
    _assembly_notes = list(getattr(plan, "assumptions", []) or [])
    plan = attach_alternatives(plan, snapshot)
    from ...itinerary.legs import annotate_legs

    plan = annotate_legs(plan)  # F-30 display legs + fare materialisation
    # R12 交通桥卡改为响应件（与回城卡同契约）：装配期不挂——
    # api._plan_for_response 在下发副本上幂等挂载，session/持久态
    # 零桥卡（编辑校验/挪位/LLM 卡单不受渲染件扰动）。
    plan.assumptions = render_disclosures(solution, snapshot, lang=lang)
    if intake_notes:
        plan.assumptions.extend(intake_notes)
    if _assembly_notes:
        plan.assumptions.extend(_assembly_notes)
    if gap_notes:
        plan.assumptions.extend(gap_notes)
    return plan
