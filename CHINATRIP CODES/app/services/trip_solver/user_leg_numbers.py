"""段间交通班次号：按距离选默认表 → 查时刻 → 按中午规则定日（2026-12-07 用户四条令）。

H5 规划表单在每一对相邻城市之间提供一个班次号输入框：
    起始城市 [0] 中间城市1 [1] 中间城市2 [2] 结束城市
本模块在引擎出图后把这三个用户班次落到对应的城际腿上：

1. **默认交通工具按距离**：直线 >600km 选航班（flight_seed 快照/VariFlight），
   ≤600km 选火车（train cache/12306）——与 planner FLIGHT_OVER_TRAIN_KM 同闸；
   距离取 CITY_COORDS，缺坐标按未知处理（不猜）。
2. **查表**：班次号先去默认交通工具的表查 dep/duration/arr（开始时刻/时长/
   结束时刻）；查不到再去另一张表查。两条表都没有 → 不动腿、不造号、披露。
3. **日期**（中午规则）：出发时刻 >12:00 → 日期取**离开城市的最后一天**；
   <12:00 → 取**到达城市的第一天**；恰好 12:00 算下午（离开城末日）。
   逐城日窗取 c17_city_days.city_day_windows，与引擎分城天数同口径；缺窗
   回退到该腿当前日（不猜日期）。

纯 IO + 确定性回填：async（service.search 是 async），由 api 缝在 to_thread
之后 await；用户班次权威——只动与 (from_city, to_city) 对应的 xfer 腿，
查到的时刻/号码直接盖上去，不覆盖别的腿；失败只披露不抛，绝不 5xx。
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import logging
import re
from time import monotonic
from typing import Optional

logger = logging.getLogger(__name__)

FLIGHT_OVER_TRAIN_KM = 600  # 与 app.services.agent.plan 同闸

_TRAIN_NO_RE = re.compile(r"^[GDCZTKYLS]\d{1,4}$")
_FLIGHT_NO_RE = re.compile(r"^(?![GDCZTKYLS]\d+$)[A-Z0-9]{2}\d{1,4}[A-Z]?$")


def _norm_city(c) -> str:
    return str(c or "").strip().removesuffix("市")


def detect_kind(number: str) -> str:
    """班次号 → "train" | "flight"；格式不符 = ""。"""
    n = str(number or "").strip().upper()
    if _TRAIN_NO_RE.match(n):
        return "train"
    if _FLIGHT_NO_RE.match(n):
        return "flight"
    return ""


def default_mode_by_distance(from_city: str, to_city: str) -> str:
    """距离闸：>600km 飞机、≤600km 火车；缺坐标查询失败回 "train"（保守）。"""
    try:
        from app.services.itinerary.models import GeoPoint
        from app.services.itinerary.rules import haversine_km
        from app.services.weather_open_meteo import CITY_COORDS

        a = CITY_COORDS.get(_norm_city(from_city)) or CITY_COORDS.get(
            str(from_city or "").strip()
        )
        b = CITY_COORDS.get(_norm_city(to_city)) or CITY_COORDS.get(
            str(to_city or "").strip()
        )
        if not a or not b:
            return "train"
        km = haversine_km(
            GeoPoint(lon=float(a[1]), lat=float(a[0])),
            GeoPoint(lon=float(b[1]), lat=float(b[0])),
        )
        return "flight" if km > FLIGHT_OVER_TRAIN_KM else "train"
    except Exception:  # noqa: BLE001 - 缺依赖/脏坐标不阻塞
        return "train"


def _leg_date_iso(start_date: Optional[str], day: int) -> str:
    if not start_date:
        return ""
    try:
        base = _dt.date.fromisoformat(str(start_date)[:10])
    except ValueError:
        return ""
    return (base + _dt.timedelta(days=max(day, 1) - 1)).isoformat()


def target_day(
    *,
    from_city: str,
    to_city: str,
    dep_time,
    windows: dict,
    fallback_day: int,
) -> int:
    """中午规则：出发 >12:00 → 离开城日窗末日；<12:00 → 到达城日窗首日。"""
    afternoon = dep_time is not None and (dep_time.hour, dep_time.minute) >= (12, 0)
    city = from_city if afternoon else to_city
    win = windows.get(_norm_city(city))
    if not win:
        return fallback_day
    start, end = int(win[0]), int(win[1])
    return max(1, end if afternoon else start)


async def _search_table(service, number: str, from_city: str, to_city: str, iso: str):
    """在一张表里按班次号找；命中返回 (kind, option)，否则 None。"""
    if service is None or not iso:
        return None
    try:
        options = await service.search(from_city, to_city, iso)
    except Exception:  # noqa: BLE001 - 源失败当无此表记录，继续下一张表
        logger.warning(
            "user_leg_numbers: %s %s→%s %s lookup failed",
            type(service).__name__,
            from_city,
            to_city,
            iso,
            exc_info=True,
        )
        return None
    for o in options or ():
        no = str(getattr(o, "train_no", None) or getattr(o, "flight_no", None) or "")
        if no.strip().upper() == number:
            return o
    return None


async def _search_table_bounded(service, number, from_city, to_city, iso, deadline):
    """同一张表的查询受生成墙钟预算约束；到点抛 TimeoutError 由调用方披露。"""
    if deadline is None:
        return await _search_table(service, number, from_city, to_city, iso)
    rem = max(0.0, deadline - monotonic())
    if rem <= 0.0:
        raise asyncio.TimeoutError
    return await asyncio.wait_for(
        _search_table(service, number, from_city, to_city, iso), timeout=rem
    )


async def apply_user_leg_numbers(
    plan,
    *,
    leg_numbers: Optional[list[str]],
    cities: Optional[list[str]],
    city_days: Optional[dict],
    origin_days: int,
    days: int,
    start_date: Optional[str],
    trains=None,
    flights=None,
    assumptions: Optional[list[str]] = None,
    deadline: Optional[float] = None,
) -> list[str]:
    """把 H5 三个段间班次号落到计划；返回披露行（空=无动作）。

    leg_numbers = [起始→中间1, 中间1→中间2, 中间2→结束]；空串跳过。
    只对「号码对应表实际命中」的腿动刀：盖 mode/号码/dep/arr/duration，
    并按中午规则把腿挪到目标日（candidate 深拷贝 + 轻量 reconcile）。

    2026-12-07 提速：班次号格式已唯一确定表（火车号不可能出现在航班表，
    反之亦然），因此格式明确的号只查一张表；查表受 ``deadline`` 墙钟预算
    约束，到点未查完的段保留原时刻并披露，不把生成尾段拖成分钟级。
    """
    if plan is None or not leg_numbers or trains is None and flights is None:
        return []
    city_list = [c for c in (cities or ()) if c]
    if len(city_list) < 2:
        return []
    try:
        from app.services.trip_solver.model.c17_city_days import city_day_windows

        windows = city_day_windows(city_list, days, city_days or {}, origin_days or 0)
    except Exception:  # noqa: BLE001
        windows = {}

    from app.services.agent.plan import (
        _fallback_sequence_times,
        _reconcile_transfer_days,
        _resync_day_base_cities,
    )
    from app.services.itinerary.legs import annotate_legs

    notes: list[str] = []
    candidate = plan.model_copy(deep=True)
    changed = False
    budget_hit = 0

    for i, raw_no in enumerate(leg_numbers):
        if i + 1 >= len(city_list):
            break
        if deadline is not None and monotonic() >= deadline:
            budget_hit = sum(
                1 for n in leg_numbers[i:] if str(n or "").strip()
            )
            break
        number = str(raw_no or "").strip().upper()
        if not number:
            continue
        from_city, to_city = city_list[i], city_list[i + 1]
        # 与计划中的 xfer 腿匹配（城市归一）
        leg = next(
            (
                t
                for d in candidate.days
                for t in d.items
                if getattr(t, "from_city", None)
                and getattr(t, "to_city", None)
                and _norm_city(t.from_city) == _norm_city(from_city)
                and _norm_city(t.to_city) == _norm_city(to_city)
                and str(getattr(t, "item_id", "")).startswith("xfer")
            ),
            None,
        )
        if leg is None:
            notes.append(
                f"{from_city}→{to_city} 班次 {number} 在行程中无对应城际腿，已跳过。"
            )
            continue
        # 距离闸定默认表；格式明确的班次号只可能存在对应表里，跳过注定
        # 查不到的另一张表（12306 冷缓存时这一步能省下一整轮多源超时）。
        default = default_mode_by_distance(from_city, to_city)
        explicit_kind = detect_kind(number)
        if explicit_kind == "train":
            sources = (trains,)
        elif explicit_kind == "flight":
            sources = (flights,)
        else:
            sources = (
                (trains, flights) if default == "train" else (flights, trains)
            )
        iso = (
            _leg_date_iso(start_date or getattr(candidate, "start_date", None), leg.day)
            or _dt.date.today().isoformat()
        )
        hit = None
        for service in sources:
            try:
                hit = await _search_table_bounded(
                    service, number, from_city, to_city, iso, deadline
                )
            except asyncio.TimeoutError:
                budget_hit = sum(
                1 for n in leg_numbers[i:] if str(n or "").strip()
            )
                break
            if hit is not None:
                break
        if budget_hit:
            break
        if hit is None:
            notes.append(
                f"{from_city}→{to_city} 班次 {number} 时刻表里没查到，"
                "该腿保持原时刻。"
            )
            continue
        dep = getattr(hit, "dep_time", None)
        arr = getattr(hit, "arr_time", None)
        dur = int(getattr(hit, "duration_minutes", 0) or 0)
        kind = explicit_kind or default
        leg.mode = kind
        if kind == "train":
            leg.train_no, leg.flight_no = number, None
        else:
            leg.train_no, leg.flight_no = None, number
        if dep is not None:
            leg.start_time = dep
        if arr is not None:
            leg.end_time = arr if arr >= dep else _dt.time(23, 59)
        if dur > 0:
            leg.duration_minutes = dur
        # 中午规则定日
        new_day = target_day(
            from_city=from_city,
            to_city=to_city,
            dep_time=dep,
            windows=windows,
            fallback_day=leg.day,
        )
        if new_day != leg.day:
            src = next((d for d in candidate.days if leg in d.items), None)
            dst = next((d for d in candidate.days if d.day == new_day), None)
            if src is not None and dst is not None:
                src.items.remove(leg)
                dst.items.insert(0, leg)
                leg.day = new_day
                changed = True
                notes.extend(
                    _resync_day_base_cities(
                        candidate, from_day=min(src.day, new_day)
                    )
                )
        stamp = dep.strftime("%H:%M") if dep is not None else "?"
        notes.append(
            f"{from_city}→{to_city} 已按班次 {number} 排（第{new_day}天 "
            f"{stamp} 出发，按当日时刻表）。"
        )
        changed = True

    if budget_hit:
        notes.append(
            f"本次为控制等待时长，{budget_hit} 段班次未查完"
            "（保留原时刻，稍后刷新补齐）。"
        )

    if not changed:
        return notes
    try:
        notes.extend(
            _reconcile_transfer_days(candidate, user_edit=True, keep_stranded=True)
        )
        _fallback_sequence_times(candidate, keep_list_order=True)
        annotate_legs(candidate)
    except Exception:  # noqa: BLE001 - 尾部收口失败不丢已落位的班次
        logger.warning("user_leg_numbers: reconcile tail failed", exc_info=True)
    plan.days = candidate.days
    plan.cities = candidate.cities
    return notes
