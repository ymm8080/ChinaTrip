"""R89：高德端点级熔断——限流/配额/WAF/连续超时期间不再逐腿空转。

现场（2026-12-04 生产）：一次 GET 刷新赶上高德 QPS 限流
（info=CUQPS_HAS_EXCEEDED_THE_LIMIT）+ amap request timed out，几十条腿
逐条重试、每条等满 timeout，两个 uvicorn 事件循环双双堵死、/health 30s
不答。熔断后这些腿立即失败，读路径回到秒级。

口径：
* 按**完整端点路径**记账（配额池/风控端点族独立，text 被打下不能连坐 around）；
* 容量类错误（10021 配额 / WAF 处罚页 / 10002 / CUQPS 限流）→ 立刻熔断 60s；
* 连续 5 次超时 → 熔断 30s（单次超时语义不变，仍抛 AmapTimeoutError）；
* 任一次成功即清零。
"""

import asyncio

import httpx
import pytest

from app.services.amap_client import (
    AmapCircuitOpenError,
    AmapClient,
    AmapQuotaExhaustedError,
    AmapServiceUnavailableError,
    AmapTimeoutError,
    breaker_open_for,
)

BASE = "https://restapi.amap.test/v3"
QUOTA_BODY = {
    "status": "0",
    "info": "DAILY_QUERY_OVER_LIMIT",
    "infocode": "10021",
}
CUQPS_BODY = {
    "status": "0",
    "info": "CUQPS_HAS_EXCEEDED_THE_LIMIT",
    "infocode": "10044",
}
OK_BODY = {"status": "1", "info": "OK", "infocode": "10000", "routes": []}


def _client(handler) -> AmapClient:
    return AmapClient(
        key="test-key",
        base_url=BASE,
        timeout_seconds=0.5,
        transport=httpx.MockTransport(handler),
    )


def _counting_handler(body: dict, calls: list):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json=body)

    return handler


def test_capacity_error_trips_and_second_call_is_zero_io():
    """配额尽 → 立刻熔断；下一次同端点调用不再发请求（calls 不增长）。"""
    calls: list[str] = []
    client = _client(_counting_handler(QUOTA_BODY, calls))

    with pytest.raises(AmapQuotaExhaustedError):
        asyncio.run(client._request_json("/direction/driving", {}))
    assert breaker_open_for("/direction/driving")
    assert len(calls) == 1

    with pytest.raises(AmapCircuitOpenError):
        asyncio.run(client._request_json("/direction/driving", {}))
    assert len(calls) == 1, "熔断期内不得再发网络请求"


def test_other_endpoints_not_tripped():
    """端点族独立：driving 被熔断，geocode 照常可用。"""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/driving"):
            return httpx.Response(200, json=QUOTA_BODY)
        return httpx.Response(200, json=OK_BODY)

    client = _client(handler)
    with pytest.raises(AmapQuotaExhaustedError):
        asyncio.run(client._request_json("/direction/driving", {}))
    data = asyncio.run(client._request_json("/geocode/geo", {}))
    assert data["status"] == "1"
    assert len(calls) == 2


def test_cuqs_qps_limit_counts_as_capacity_error():
    """生产实录的 info=CUQPS_HAS_EXCEEDED_THE_LIMIT（非 10002）也要熔断。"""
    calls: list[str] = []
    client = _client(_counting_handler(CUQPS_BODY, calls))
    with pytest.raises(AmapServiceUnavailableError):
        asyncio.run(client._request_json("/direction/walking", {}))
    assert breaker_open_for("/direction/walking")
    with pytest.raises(AmapCircuitOpenError):
        asyncio.run(client._request_json("/direction/walking", {}))


def test_success_clears_breaker(monkeypatch):
    """熔断冷却结束后成功一次即清零，不残留半开状态。"""
    from app.services.amap_client import _BREAKERS

    client = _client(_counting_handler(OK_BODY, []))
    # 手工置一个已过期的冷却点，模拟「冷却结束」
    _BREAKERS["/geocode/geo"] = {"open_until": 0.0, "timeouts": 3.0}
    assert not breaker_open_for("/geocode/geo")
    asyncio.run(client._request_json("/geocode/geo", {}))
    assert _BREAKERS["/geocode/geo"]["timeouts"] == 0.0


def test_consecutive_timeouts_trip_after_threshold():
    """连续 5 次超时后熔断：第 6 次直接 circuit open，不再等满 timeout。"""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        raise httpx.ReadTimeout("simulated timeout")

    client = _client(handler)
    for _ in range(5):
        with pytest.raises(AmapTimeoutError):
            asyncio.run(client._request_json("/direction/driving", {}))
    assert breaker_open_for("/direction/driving")
    assert len(calls) == 5
    with pytest.raises(AmapCircuitOpenError):
        asyncio.run(client._request_json("/direction/driving", {}))
    assert len(calls) == 5
