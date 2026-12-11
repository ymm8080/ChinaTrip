# -*- coding: utf-8 -*-
"""出站盘最后一道物理可行收口（铁律 1/7）。

只作用于**响应副本**：上游已有 ``enforce_travel_gaps`` / ``_open_meal_leg_gaps``，
但它们跑在自由餐推荐、桥卡重挂和时间线收口之前。2026-12-07 上海 D8/D9
实报：出站副本里两件 480 分钟整日件同日重叠，晚饭真店 19:15 开场紧贴
19:15 散场的游船、20:45 收尾距外滩 21:00 只 15 分钟（两处需 30 分钟）。
本模块在交付/校验之前按校验器同一口径再扫一遍，修不动就诚实移出并披露，
绝不把已知不可行的时刻表交给用户。
"""

from datetime import time

from app.services.itinerary.models import (
    ItineraryPlan,
    UnplacedCandidate,
    VisitItem,
)
from app.services.itinerary.rules import travel_gap_needed
from app.services.itinerary.scoring import DAY_VISIT_BUDGET_MINUTES
from app.services.lang_ctx import L

# 与 agent.plan.MEAL_CARD_SLOT_DURATIONS 的紧凑档一致：午/茶 30，晚 45。
_MEAL_MIN_MINUTES = {"lunch": 30, "tea": 30, "dinner": 45}
_MEAL_WINDOW = {
    "lunch": (11 * 60, 15 * 60),
    "tea": (14 * 60, 17 * 60),
    "dinner": (17 * 60, 22 * 60),
}


def _mins(t: time) -> int:
    return t.hour * 60 + t.minute


def _hhmm(minutes: int) -> time:
    minutes = min(minutes, 24 * 60 - 1)
    return time(minutes // 60, minutes % 60)


def _category(item: VisitItem) -> str:
    return str(getattr(item, "category", "") or "")


def _end_minutes(item: VisitItem) -> int:
    if item.end_time is not None:
        return _mins(item.end_time)
    return _mins(item.start_time) + int(item.duration_minutes or 0)


def _is_full_day(item: VisitItem) -> bool:
    """与 agent.plan._is_full_day_item 同口径（整日件 ≥360 分钟），只看
    已排时刻的非餐宿非换乘卡；不靠 duration 字段——出站副本可能被收口
    改过时长，实际窗口才是交付真相。"""
    if (
        not isinstance(item, VisitItem)
        or item.start_time is None
        or item.end_time is None
    ):
        return False
    if _category(item) in ("food", "hotel", "transfer", "transport"):
        return False
    minutes = int(item.duration_minutes or 0) or _end_minutes(item) - _mins(
        item.start_time
    )
    return minutes >= DAY_VISIT_BUDGET_MINUTES


#: 系统自动餐卡 id 双家族：legacy/荐点占位卡（`food-lunch-ph*` /
#: `food-dinner-ph*`）与装配占位卡（`meal-lunch-<day>` / `meal-dinner-<day>`）。
#: 2026-12-09 用户实报 Day8「弦月窗LUNETTE BY AMANDA(复兴路店) 21:37 散场到
#: M50创意园 21:37 开场仅 0 分钟」：自由餐推荐把占位卡**原地换成真餐厅**
#: （名字/坐标/poi_id 都换、item_id 不动），旧判据只认 `food-` 前缀，换店后
#: 新址与下一站之间才出现的真实车程没有任何一道闸收口（`enforce_travel_gaps`
#: 在 keep/both 读路径上刻意不跑），错误一路交付到用户眼前。两族必须同认。
_MEAL_CARD_ID_PREFIXES = ("food-", "meal-lunch-", "meal-dinner-")


def _is_system_meal_card(item: VisitItem) -> bool:
    """系统自动餐卡（两族 id 同认）；用户手钉由 close_out_meal_gaps 另判。"""
    if _category(item) != "food":
        return False
    raw = str(getattr(item, "item_id", "") or "")
    return raw.startswith(_MEAL_CARD_ID_PREFIXES)


def _meal_slot(item: VisitItem) -> str:
    """餐卡槽位：id 优先（food-dinner-ph-d9），名字兜底。"""
    raw = (
        f"{getattr(item, 'item_id', '') or ''} {getattr(item, 'name', '') or ''}"
    ).lower()
    if "dinner" in raw or "晚饭" in raw or "晚餐" in raw:
        return "dinner"
    if "tea" in raw or "下午茶" in raw:
        return "tea"
    return "lunch"


def drop_full_day_collisions(plan: ItineraryPlan) -> list[str]:
    """同日多件整日件：保留第一件，其余移出并落 unplaced（想去 chip）。

    生成端 ``_drop_same_day_full_days`` 管新计划；这里兜住存量会话/旁路
    写入的脏盘。不挪动保留件的时刻，不碰其它卡，幂等。
    """
    notes: list[str] = []
    for day in plan.days:
        full = [i for i in day.items if _is_full_day(i)]
        if len(full) < 2:
            continue
        keep = full[0]
        for surplus in full[1:]:
            day.items = [i for i in day.items if i is not surplus]
            unplaced = list(plan.unplaced or ())
            unplaced.append(
                UnplacedCandidate(
                    name=surplus.name,
                    name_en=surplus.name_en,
                    poi_id=surplus.poi_id,
                    category=surplus.category,
                    tier=surplus.tier,
                    duration_minutes=surplus.duration_minutes,
                    location=surplus.location,
                    city=surplus.city,
                    day_hint=day.day,
                    reason="yield_full_day",
                )
            )
            plan.unplaced = unplaced
            notes.append(
                L(
                    f"第{day.day}天「{surplus.name}」与「{keep.name}」同为整日件，"
                    "一天排不下，本次未排入（要加回请说）",
                    f'Day {day.day}: "{surplus.name}" and "{keep.name}" both need a '
                    "full day; only one could be scheduled (ask to swap)",
                )
            )
    return notes


def close_out_meal_gaps(plan: ItineraryPlan) -> list[str]:
    """餐卡与前后站的通勤腿按铁律 7 口径收口。

    只处理系统自动餐卡（``food-*`` / ``meal-lunch-*`` / ``meal-dinner-*`` 且
    非硬钉；自由餐推荐会把占位卡原地换成真餐厅而 id 不变，两族都必须收口）：
    在不挪动前后景点时刻的前提下，把餐卡挪进「前站收尾 + 腿」到「后站开场
    − 腿」之间；放不下完整 60/90 分钟时缩到紧凑档（30/45），再放不下就移出
    并披露。与其留 0 分钟贴排的假行程，不如明说这顿饭排不进去。
    """
    notes: list[str] = []
    for day in plan.days:
        chain: list[VisitItem] = sorted(
            (
                i
                for i in day.items
                if isinstance(i, VisitItem)
                and i.start_time is not None
                and i.end_time is not None
                and _category(i) not in ("transfer", "transport")
                and not str(getattr(i, "item_id", "") or "").startswith("leg-bridge-")
            ),
            key=lambda i: (i.start_time, i.end_time),
        )
        for idx, meal in enumerate(chain):
            if not _is_system_meal_card(meal):
                continue
            if meal.pinned and not meal.must and not meal.soft_pin:
                continue  # 用户手钉（铁律 19）
            prev = chain[idx - 1] if idx > 0 else None
            nxt = chain[idx + 1] if idx + 1 < len(chain) else None
            need_prev = travel_gap_needed(prev, meal) if prev is not None else None
            need_next = travel_gap_needed(meal, nxt) if nxt is not None else None
            if need_prev is None and need_next is None:
                continue
            start, end = _mins(meal.start_time), _end_minutes(meal)
            earliest = (
                _end_minutes(prev) + int(need_prev)
                if prev is not None and need_prev is not None
                else start
            )
            latest_end = (
                _mins(nxt.start_time) - int(need_next)
                if nxt is not None and need_next is not None
                else end
            )
            if start >= earliest and end <= latest_end:
                continue
            slot = _meal_slot(meal)
            lo, hi = _MEAL_WINDOW[slot]
            slot_lo = max(earliest, lo)
            slot_hi = min(latest_end, hi)
            min_dur = _MEAL_MIN_MINUTES[slot]
            available = slot_hi - slot_lo
            if available < min_dur:
                day.items = [i for i in day.items if i is not meal]
                notes.append(
                    L(
                        f"第{day.day}天「{meal.name}」前后通勤腿占满空档，"
                        "本次未排入（可在附近自行用餐）",
                        f'Day {day.day}: "{meal.name}" could not fit between '
                        "travel legs and was left out (dine nearby on your own)",
                    )
                )
                continue
            dur = min(int(meal.duration_minutes or 0) or (end - start), available)
            new_start = min(max(start, slot_lo), slot_hi - dur)
            if new_start == start and dur == end - start:
                continue
            meal.duration_minutes = dur
            meal.start_time = _hhmm(new_start)
            meal.end_time = _hhmm(new_start + dur)
            notes.append(
                L(
                    f"第{day.day}天「{meal.name}」调整为 "
                    f"{meal.start_time:%H:%M}-{meal.end_time:%H:%M}，"
                    "为前后站点留出通勤腿",
                    f'Day {day.day}: "{meal.name}" moved to '
                    f"{meal.start_time:%H:%M}-{meal.end_time:%H:%M} to keep "
                    "travel legs before and after",
                )
            )
    return notes


def close_out_response(plan: ItineraryPlan) -> list[str]:
    """整日件撞天 + 餐卡腿两项出站收口，返回需要写入 assumptions 的披露。"""
    return drop_full_day_collisions(plan) + close_out_meal_gaps(plan)
