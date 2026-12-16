"""VariFlight 航班数据源适配（2026-10-28 骨架；2026-12-07 接入种子兜底）。

纪律与火车同门：settings.flight_api_key 为空 → build_flight_service 走本地
种子库（app/services/flight_seed.py）或 MockFlightService（零网络零行为变
化，测试/离线默认态）；配置 key 后规划单例切到本适配器，pick_best_flight/
转场管线零改动。城市→IATA 城市码映射在 flights.CITY_AIRPORTS（与种子库
共用一张表，避免两处漂移）。

降级阶梯（本类永不 raise，绝不掀翻规划回合）：
进程内缓存命中 → 实时查询 → 陈旧缓存 → 本地种子库 → []（调用方既有占位
回退语义，与 pick_best_flight 返回 None 同义）。

契约现状（2026-12-07 实测）：open-al.variflight.com 已下线（/api/searchflights
返回 404），官方现行入口是 MCP —— https://ai.variflight.com/servers/aviation/mcp，
X-API-Key 头，searchFlightsByDepArr 50 credits/次（≈¥0.5）。故本类的 HTTP
契约保留但不再可用；真实数据的主路径是「本地种子库 + scripts/
refresh_flight_seed.py 按换季日刷新」，见 flight_seed.py 模块注释。
"""

from __future__ import annotations

import logging
import time

import httpx

from app.services.flight_seed import SEED_PATH, SeedFlightService, load_seed
from app.services.flights import (
    CITY_AIRPORTS,
    FlightOption,
    FlightService,
    MockFlightService,
    bare_city,
    parse_hhmm,
)

logger = logging.getLogger(__name__)


class VariFlightFlightService(FlightService):
    """VariFlight 适配器：search 查询 + 进程内 TTL 缓存 + 失败降级。

    调用方（pick_best_flight→转场管线）对 []/None 已有占位回退语义，
    本类永不 raise。缓存键 (城市码, 城市码, date)，命中即零 HTTP；
    过期/失败时按序降级：陈旧缓存 → 种子库 → []。
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://open-al.variflight.com",
        timeout_seconds: float = 5.0,
        cache_ttl_seconds: float = 6 * 3600.0,
        cache: dict | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        fallback: FlightService | None = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._ttl = cache_ttl_seconds
        # cache 外置可注入（测试断言命中/写回；进程内默认内存 dict）
        self._cache: dict[tuple[str, str, str], tuple[float, list[FlightOption]]] = (
            cache if cache is not None else {}
        )
        self._transport = transport
        # 实时源拿不到时顶上（通常为本地种子库；None = 直接降级 []）
        self._fallback = fallback

    async def search(
        self, from_city: str, to_city: str, date: str
    ) -> list[FlightOption]:
        if from_city == to_city:
            return []
        dep = CITY_AIRPORTS.get(bare_city(from_city))
        arr = CITY_AIRPORTS.get(bare_city(to_city))
        if not dep or not arr:
            return []
        key = (dep, arr, date)
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
        try:
            options = await self._fetch(dep, arr, date)
        except Exception:  # noqa: BLE001 — 任何失败降级，绝不掀翻规划
            logger.warning(
                "variflight: search %s→%s %s failed, degrading (cache→seed→empty)",
                dep,
                arr,
                date,
                exc_info=True,
            )
            if hit is not None:
                return hit[1]
            return await self._fallback_search(from_city, to_city, date)
        if options:
            self._cache[key] = (now + self._ttl, options)
            return options
        return await self._fallback_search(from_city, to_city, date)

    async def _fallback_search(
        self, from_city: str, to_city: str, date: str
    ) -> list[FlightOption]:
        if self._fallback is None:
            return []
        try:
            return await self._fallback.search(from_city, to_city, date)
        except Exception:  # noqa: BLE001 — 兜底源同样不许掀翻规划
            logger.warning("variflight: fallback source failed", exc_info=True)
            return []

    async def _fetch(self, dep: str, arr: str, date: str) -> list[FlightOption]:
        # 2026-12-07：该 HTTP 契约对应的 open-al.variflight.com 已下线（404）。
        # 保留形状以便日后重指；解析/缓存/降级已按最终形状写死。
        async with httpx.AsyncClient(
            base_url=self._base_url,
            timeout=self._timeout,
            transport=self._transport,
        ) as client:
            resp = await client.get(
                "/api/searchflights",
                params={
                    "appid": self._api_key,
                    "departure": dep,
                    "arrival": arr,
                    "date": date,
                },
            )
            resp.raise_for_status()
            return self._parse(resp.json())

    @staticmethod
    def _parse(payload: object) -> list[FlightOption]:
        if not isinstance(payload, dict):
            return []
        rows = payload.get("flights")
        if not isinstance(rows, list):
            return []
        out: list[FlightOption] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            fno = str(row.get("flightNo") or row.get("flight_no") or "").strip()
            dep = parse_hhmm(row.get("depTime") or row.get("dep_time"))
            arr = parse_hhmm(row.get("arrTime") or row.get("arr_time"))
            if not fno or dep is None or arr is None:
                continue
            raw_dur = row.get("duration") or row.get("duration_minutes")
            try:
                minutes = int(raw_dur) if raw_dur is not None else None
            except (TypeError, ValueError):
                minutes = None
            if minutes is None or minutes <= 0:
                diff = (arr.hour * 60 + arr.minute) - (dep.hour * 60 + dep.minute)
                minutes = diff + 1440 if diff <= 0 else diff
            out.append(FlightOption(fno, dep, arr, minutes))
        return out


def build_flight_service(settings) -> FlightService:
    """装配入口（api/plan.py 单例与测试共用）。

    阶梯：key → 实时源（种子库兜底）；否则有种子库 → 种子库（零网络）；
    否则 Mock（零行为变化）。

    用户 2026-12-07 拍板：主路径是「本地全国时刻快照 + 换季刷新」，实时源
    不是必需。因此 flight_api_key 留空即走种子库，不产生任何外呼。
    """
    seed_path = getattr(settings, "flight_seed_path", "") or SEED_PATH
    seed = load_seed(seed_path)
    seed_service = SeedFlightService(seed) if seed is not None else None
    key = (getattr(settings, "flight_api_key", "") or "").strip()
    if key:
        return VariFlightFlightService(
            key,
            timeout_seconds=getattr(settings, "flight_api_timeout_seconds", 5.0),
            fallback=seed_service,
        )
    if seed_service is not None:
        return seed_service
    return MockFlightService()
