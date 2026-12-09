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
        if isinstance(i, VisitItem)
        and i is not meal
        and _sight_location(i) is not None
    ]
    prevs = [i for i in locs if _mins(i.end_time) <= start]
    nexts = [i for i in locs if _mins(i.start_time) >= end]
    prev = max(prevs, key=lambda i: _mins(i.end_time), default=None)
    nxt = min(nexts, key=lambda i: _mins(i.start_time), default=None)
    host = next(
        (
            i
            for i in locs
            if _mins(i.start_time) <= start and end <= _mins(i.end_time)
        ),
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
            str(i.poi_id)
            for i in day.items
            if isinstance(i, VisitItem) and i.poi_id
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
                    key = (
                        max(distances),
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
