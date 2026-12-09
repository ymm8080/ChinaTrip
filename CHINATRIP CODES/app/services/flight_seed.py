"""航班时刻种子库（2026-12-07 用户拍板：全国快照 + 换季刷新）。

背景：MockFlightService 的 09:00/12:00/180 分钟是编出来的（北京→西安真实
block time 约 2h05-2h15）；飞常准按次计费（searchFlightsByDepArr 50
credits/次 ≈ ¥0.5），个人开发者不宜在每次规划时外呼。用户选择：把真实
时刻**一次性**存成本地快照（seed），规划引擎零网络、零费用读本地表。

刷新节律（IATA 全球统一换季日）：夏季时刻 = 3 月最后一个周日起；冬季时刻
= 10 月最后一个周日起。快照按季命名并记录 valid_from/valid_until；跨季未
刷新只做 log warning —— 时刻会漂，但绝不崩、绝不改行为。

铁律：本层不发明任何航班。routes 为空 → search 返回 []（调用方既有占位
回退语义，与 Mock 空班同义），绝不猜班号、绝不猜时刻。

刷新工具：scripts/refresh_flight_seed.py（走 VariFlight MCP 拉全国 37 城
城际对，写回本文件）。存储格式见 SEED_PATH 指向的 JSON。
"""

from __future__ import annotations

import calendar
import json
import logging
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from app.services.flights import (
    CITY_AIRPORTS,
    FlightOption,
    FlightService,
    bare_city,
    parse_hhmm,
)

logger = logging.getLogger(__name__)

#: 快照文件（随代码提交；刷新脚本原子覆盖写）
SEED_PATH = Path(__file__).resolve().parent / "data" / "flight_seed.json"


@dataclass(frozen=True)
class SeasonWindow:
    """IATA 航季窗口（闭开区间：valid_from ≤ d < valid_until）。"""

    label: str
    valid_from: date
    valid_until: date


def last_sunday(year: int, month: int) -> date:
    """某年某月最后一个周日（IATA 换季日锚点）。"""
    last_day = calendar.monthrange(year, month)[1]
    d = date(year, month, last_day)
    # weekday(): 周一=0 … 周日=6 → 回退到最近一个周日
    return d - timedelta(days=(d.weekday() + 1) % 7)


def season_window(today: date) -> SeasonWindow:
    """today 所属航季及其边界（3 月最后一个周日 / 10 月最后一个周日）。"""
    y = today.year
    summer_start = last_sunday(y, 3)
    winter_start = last_sunday(y, 10)
    if today >= winter_start:
        return SeasonWindow(
            f"{y}-{y + 1} winter", winter_start, last_sunday(y + 1, 3)
        )
    if today >= summer_start:
        return SeasonWindow(f"{y} summer", summer_start, winter_start)
    return SeasonWindow(
        f"{y - 1}-{y} winter", last_sunday(y - 1, 10), summer_start
    )


def next_refresh_date(today: date) -> date:
    """下一次换季日（严格晚于 today）。"""
    y = today.year
    candidates = [
        last_sunday(y, 3),
        last_sunday(y, 10),
        last_sunday(y + 1, 3),
        last_sunday(y + 1, 10),
    ]
    return min(d for d in candidates if d > today)


def _as_date(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class FlightSeed:
    """一季的全国时刻快照：routes 键为「出发城市码|到达城市码」。"""

    season: str
    valid_from: date | None
    valid_until: date | None
    generated_at: str
    source: str
    routes: dict[str, tuple[FlightOption, ...]]

    @property
    def route_count(self) -> int:
        return len(self.routes)

    @property
    def flight_count(self) -> int:
        return sum(len(v) for v in self.routes.values())

    def options(self, dep: str, arr: str) -> tuple[FlightOption, ...]:
        """按城市码取当日班次；无该航线返回 ()。"""
        return self.routes.get(f"{dep}|{arr}", ())

    def is_stale(self, today: date) -> bool:
        return self.valid_until is not None and today >= self.valid_until


def _parse_routes(raw: object) -> dict[str, tuple[FlightOption, ...]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, tuple[FlightOption, ...]] = {}
    for key, rows in raw.items():
        if not isinstance(key, str) or "|" not in key or not isinstance(rows, list):
            continue
        options: list[FlightOption] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            fno = str(row.get("flight_no") or "").strip()
            dep = parse_hhmm(row.get("dep"))
            arr = parse_hhmm(row.get("arr"))
            if not fno or dep is None or arr is None:
                continue
            try:
                minutes = int(row.get("duration_minutes") or 0)
            except (TypeError, ValueError):
                minutes = 0
            if minutes <= 0:
                diff = (arr.hour * 60 + arr.minute) - (dep.hour * 60 + dep.minute)
                minutes = diff + 1440 if diff <= 0 else diff
            options.append(FlightOption(fno, dep, arr, minutes))
        if options:
            out[key] = tuple(sorted(options, key=lambda o: o.dep_time))
    return out


def load_seed(path: str | Path | None = None) -> FlightSeed | None:
    """读快照；缺失/不可读/无有效航线 → None（调用方回退 Mock）。

    绝不因快照损坏而抛错：规划回合的可用性高于时刻表新鲜度。
    """
    p = Path(path) if path else SEED_PATH
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError):
        logger.warning("flight_seed: 快照不可读，回退占位: %s", p, exc_info=True)
        return None
    if not isinstance(payload, dict):
        return None
    routes = _parse_routes(payload.get("routes"))
    if not routes:
        return None
    return FlightSeed(
        season=str(payload.get("season") or ""),
        valid_from=_as_date(payload.get("valid_from")),
        valid_until=_as_date(payload.get("valid_until")),
        generated_at=str(payload.get("generated_at") or ""),
        source=str(payload.get("source") or ""),
        routes=routes,
    )


class SeedFlightService(FlightService):
    """读本地快照的航班源：零网络、零费用、确定性（可复现测试）。

    查不到航线返回 []——绝不拿占位班次顶替（占位是 Mock 的职责，不是本层）。
    """

    def __init__(self, seed: FlightSeed, *, today: date | None = None) -> None:
        self._seed = seed
        self._today = today or date.today()
        if seed.is_stale(self._today):
            logger.warning(
                "flight_seed: 快照已过期（season=%s, valid_until=%s）——"
                "请按换季日刷新：python scripts/refresh_flight_seed.py --refresh",
                seed.season,
                seed.valid_until,
            )

    @property
    def seed(self) -> FlightSeed:
        return self._seed

    async def search(
        self, from_city: str, to_city: str, date: str
    ) -> list[FlightOption]:
        if from_city == to_city:
            return []
        dep = CITY_AIRPORTS.get(bare_city(from_city))
        arr = CITY_AIRPORTS.get(bare_city(to_city))
        if not dep or not arr:
            return []
        # 快照是「一季的代表性时刻」：班次每日相同，date 只用于日志/排查
        return list(self._seed.options(dep, arr))
