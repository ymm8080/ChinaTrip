"""R91：占位餐卡的后置餐厅物化。

普通餐厅不是求解前置输入：日期/方向先定，餐槽落在当前站点序列里后，
才按「前后景点 + 用餐时刻」从快照餐厅池选店并物化餐卡。景区内部餐槽
优先选 `same_venue` 命中宿主的店，保持无外腿、不重复占时；外部店只改
卡面实体，时刻交给既有单遍顺延重算。
"""

from __future__ import annotations

from datetime import time
from typing import TYPE_CHECKING

from app.services.meal_periods import parse_opening_windows
from app.services.poi_names import clean_meal_slot_suffix

from ...itinerary.models import GeoPoint, VisitItem
from ..inputs.travel import haversine_km

if TYPE_CHECKING:  # pragma: no cover
    from ...itinerary.models import DayPlan, ItineraryPlan
    from ..types import FactSnapshot


def _mins(value: time | None) -> int:
    if value is None:
        return -1
    return value.hour * 60 + value.minute


def _norm_city(city: object) -> str:
    return str(city or "").strip().removesuffix("市")


def _hours_ok(candidate, start_min: int) -> bool:
    windows = parse_opening_windows(getattr(candidate, "opening_hours", None))
    if not windows:
        return True
    return any(open_m <= start_min < close_m for open_m, close_m in windows)


#: 占位餐物化的就近闸半径 km——与引擎绑定餐的硬闸
#: ``model/c09_c16.MEAL_NEAR_SIGHT_KM``（2.5）同值同义（test_remote_must_seat
#: 断言两处相等）。本模块不 import 模型层（装配层不依赖 OR-Tools）。
#:
#: 2026-12-13 慕田峪案（会话 8ce9ed1f）：外部店此前只按「到前站/后站距离
#: 取大者最小」选、没有距离闸。远郊日（慕田峪班车日）午餐占位卡排在游览
#: 之前时，锚点只剩 60km 外的景区本体——「离景区最近的城区店」胜出
#: （那家小馆·798艺术区店），坐标一挂上卡就成了「798 → 慕田峪打车 188
#: 分钟」的假腿，下游 heal_leg_gaps 据此把最高优先级的慕田峪清成无时刻。
#: 用户 2026-11-26 定版「LUNCH SHOULD BE EITHER NEAR LAST SITE OR NEAR NEXT
#: SITE DEPENDING ON TIMING」：离前后任一站都超过本半径的店不在当天动线
#: 上，宁留「自由安排」占位（读闸 heal_free_meal_cards 另按最近站 2km 补店）。
MEAL_FILL_NEAR_KM = 2.5


def _sight_location(item) -> GeoPoint | None:
    if (item.category or "") in ("food", "hotel", "transport", "transfer"):
        return None
    return item.location


def _nearest_context(
    day: DayPlan, meal: VisitItem
) -> tuple[VisitItem | None, VisitItem | None, VisitItem | None]:
    """返回（前站、后站、嵌套宿主）。"""
    start = _mins(meal.start_time)
    end = _mins(meal.end_time)
    locs = [
        i
        for i in day.items
        if isinstance(i, VisitItem) and i is not meal and _sight_location(i) is not None
    ]
    prevs = [i for i in locs if _mins(i.end_time) <= start]
    nexts = [i for i in locs if _mins(i.start_time) >= end]
    prev = max(prevs, key=lambda i: _mins(i.end_time), default=None)
    nxt = min(nexts, key=lambda i: _mins(i.start_time), default=None)
    host = next(
        (i for i in locs if _mins(i.start_time) <= start and end <= _mins(i.end_time)),
        None,
    )
    return prev, nxt, host


def fill_placeholder_meals(
    plan: ItineraryPlan, snapshot: FactSnapshot
) -> ItineraryPlan:
    candidates = list(getattr(snapshot, "candidates", ()) or ())
    if not candidates:
        return plan

    for day in plan.days:
        timed = [
            i
            for i in day.items
            if isinstance(i, VisitItem) and i.start_time is not None
        ]
        placeholders = [
            i
            for i in timed
            if (i.category or "") == "food"
            and not i.poi_id
            and str(i.item_id or "").startswith("meal-")
        ]
        if not placeholders:
            continue
        used = {
            str(i.poi_id) for i in day.items if isinstance(i, VisitItem) and i.poi_id
        }
        for meal in placeholders:
            prev, nxt, host = _nearest_context(day, meal)
            start_min = _mins(meal.start_time)
            slot = "lunch" if "lunch" in str(meal.item_id or "") else "dinner"
            best = None
            best_key = None
            for candidate in candidates:
                if _norm_city(candidate.city) != _norm_city(day.base_city):
                    continue
                if getattr(candidate, "meal_slot", None) not in (slot, "any"):
                    continue
                poi_id = str(candidate.poi_id or "")
                if not poi_id or poi_id in used:
                    continue
                if candidate.lon is None or candidate.lat is None:
                    continue
                if not _hours_ok(candidate, start_min):
                    continue
                if host is not None:
                    same = str(getattr(candidate, "same_venue", None) or "") in {
                        str(host.poi_id or ""),
                        str(host.item_id or ""),
                    }
                    km = haversine_km(
                        candidate.lon,
                        candidate.lat,
                        host.location.lon,
                        host.location.lat,
                    )
                    if not same and km > 2.0:
                        continue
                    key = (
                        0 if same else 1,
                        km,
                        -float(candidate.quality or 0.0),
                        poi_id,
                    )
                else:
                    distances = []
                    for anchor in (prev, nxt):
                        if anchor is None:
                            continue
                        distances.append(
                            haversine_km(
                                candidate.lon,
                                candidate.lat,
                                anchor.location.lon,
                                anchor.location.lat,
                            )
                        )
                    if not distances:
                        continue
                    far = max(distances)
                    if far > MEAL_FILL_NEAR_KM:
                        # 就近闸：离前站或后站任一个太远 = 不在动线上，不物化
                        # （远郊日午餐锚在 60km 外的景区本体时，任何城区店都
                        # 在此被挡——旅行人此刻在班车/景区，不在城区）。
                        continue
                    key = (
                        far,
                        -float(candidate.quality or 0.0),
                        -int(getattr(candidate, "rating_count", None) or 0),
                        poi_id,
                    )
                if best_key is None or key < best_key:
                    best, best_key = candidate, key

            if best is None:
                continue
            poi_id = str(best.poi_id)
            used.add(poi_id)
            meal.name = clean_meal_slot_suffix(best.name)
            meal.name_en = None
            meal.poi_id = poi_id
            meal.address = getattr(best, "address", None)
            meal.address_en = getattr(best, "address_en", None)
            meal.opening_hours = getattr(best, "opening_hours", None)
            if host is None:
                loc = GeoPoint(lon=float(best.lon), lat=float(best.lat))
                meal.location = loc
                meal.anchor_location = loc
                meal.anchor_from_prev = False
            else:
                # 景区内嵌：无坐标=铁律 7 断链，不产生宿主外的移动腿。
                meal.location = None
                meal.anchor_location = None
                meal.anchor_from_prev = False
    return plan
