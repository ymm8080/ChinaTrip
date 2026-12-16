"""全国航班时刻快照刷新工具（2026-12-07 用户拍板：半年一刷）。

按 IATA 换季日（3 月最后一个周日 / 10 月最后一个周日）把全国通航城市的
城际班次拉一遍，写成 app/services/data/flight_seed.json（随代码提交，规划
引擎零网络读它）。

用法::

    python scripts/refresh_flight_seed.py --check
    python scripts/refresh_flight_seed.py --refresh --api-key <KEY>
    python scripts/refresh_flight_seed.py --refresh --max-calls 100
    python scripts/refresh_flight_seed.py --refresh --pairs 北京:西安,上海:成都
    python scripts/refresh_flight_seed.py --refresh --force     # 忽略增量，全量重拉

``--check`` 退出码：0=本季快照新鲜；1=需要刷新（缺库 / 跨季）。可直接挂
Windows 任务计划或 CI。

成本：``searchFlightsByDepArr`` 50 credits/次 ≈ ¥0.5。CITY_AIRPORTS 现 37
城 → 37×36 = 1332 个方向 ≈ ¥666/季。``--max-calls`` / ``--pairs`` 控预算；
已有航线默认跳过（增量），``--force`` 才重拉。

数据源：VariFlight Aviation MCP（官方托管，streamable HTTP）。
端点 https://ai.variflight.com/servers/aviation/mcp，头 X-API-Key。
解析失败的方向把原始响应落到 data/flight_seed_raw/ 供人工核对——本工具
绝不把解析不出的内容猜成班次写进快照。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from datetime import date, datetime, timedelta, timezone
from itertools import permutations
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # 允许 `python scripts/refresh_flight_seed.py`
    sys.path.insert(0, str(ROOT))

from app.services.flight_seed import (  # noqa: E402
    SEED_PATH,
    load_seed,
    next_refresh_date,
    season_window,
)
from app.services.flights import CITY_AIRPORTS, parse_hhmm  # noqa: E402

logger = logging.getLogger("refresh_flight_seed")

MCP_URL = "https://ai.variflight.com/servers/aviation/mcp"
COST_PER_CALL_CNY = 0.5  # searchFlightsByDepArr = 50 credits，1 credit = ¥0.01
RAW_DIR = ROOT / "data" / "flight_seed_raw"

_TIME_KEYS = ("depTime", "dep_time", "planDepTime", "scheduledDepTime")
_ARR_KEYS = ("arrTime", "arr_time", "planArrTime", "scheduledArrTime")
_NO_KEYS = ("flightNo", "flight_no", "flightNumber", "flight_number")
_DUR_KEYS = ("duration", "duration_minutes", "flyTime", "flightTime")


def _first(row: dict, keys: tuple[str, ...]) -> object:
    for k in keys:
        if row.get(k) not in (None, ""):
            return row[k]
    return None


def _as_minutes(value: object) -> int:
    """「2h10m」/「130」/「02:10」→ 分钟；解析不了 0（由时刻差兜底）。"""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    m = re.fullmatch(r"(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?", s, re.IGNORECASE)
    if m and (m.group(1) or m.group(2)):
        return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
    return 0


def _rows_from_text(text: str) -> list[dict] | None:
    """从 MCP 返回的文本里取航班行；取不到返回 None（调用方存原始响应）。"""
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        payload = None
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for key in ("flights", "data", "list", "items", "result"):
            value = payload.get(key)
            if isinstance(value, list):
                return [r for r in value if isinstance(r, dict)]
            if isinstance(value, dict):
                inner = value.get("flights") or value.get("list")
                if isinstance(inner, list):
                    return [r for r in inner if isinstance(r, dict)]
        if any(k in payload for k in _NO_KEYS):
            return [payload]
    # 兜底：文本里嵌的 JSON 对象逐段取（含 flightNo 的才要）
    rows: list[dict] = []
    for chunk in re.findall(r"\{[^{}]*\}", text):
        if not any(k in chunk for k in _NO_KEYS):
            continue
        try:
            obj = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows or None


def _to_options(rows: list[dict]) -> list[dict]:
    out: list[dict] = []
    for row in rows:
        fno = str(_first(row, _NO_KEYS) or "").strip()
        dep = parse_hhmm(_first(row, _TIME_KEYS))
        arr = parse_hhmm(_first(row, _ARR_KEYS))
        if not fno or dep is None or arr is None:
            continue
        minutes = _as_minutes(_first(row, _DUR_KEYS))
        if minutes <= 0:
            diff = (arr.hour * 60 + arr.minute) - (dep.hour * 60 + dep.minute)
            minutes = diff + 1440 if diff <= 0 else diff
        out.append(
            {
                "flight_no": fno,
                "dep": dep.strftime("%H:%M"),
                "arr": arr.strftime("%H:%M"),
                "duration_minutes": minutes,
            }
        )
    # 同一班次可能因经停/共享航班重复出现：按班号去重，保首条
    seen: set[str] = set()
    unique: list[dict] = []
    for row in sorted(out, key=lambda r: r["dep"]):
        if row["flight_no"] in seen:
            continue
        seen.add(row["flight_no"])
        unique.append(row)
    return unique


async def _call_mcp(
    client: httpx.AsyncClient, api_key: str, dep: str, arr: str, day: str
) -> tuple[str | None, bool]:
    """返回 (文本, 是否致命错误)。401/403 视为致命——立刻停，不刷 1332 次。"""
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "searchFlightsByDepArr",
            "arguments": {"depcity": dep, "arrcity": arr, "date": day},
        },
    }
    resp = await client.post(MCP_URL, json=body)
    if resp.status_code in (401, 403):
        return f"[HTTP {resp.status_code}] {resp.text[:200]}", True
    resp.raise_for_status()
    payload = resp.json()
    result = payload.get("result") or {}
    parts = result.get("content") or []
    text = ""
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, dict) and part.get("type") == "text":
                text += str(part.get("text") or "")
    if result.get("isError"):
        fatal = "Invalid API key" in text or "余额不足" in text
        return text, fatal
    return text, False


def _city_pairs(spec: str | None) -> list[tuple[str, str]]:
    """→ [(出发城市码, 到达城市码)]；默认 37 城全排列双向。"""
    if spec:
        pairs: list[tuple[str, str]] = []
        for item in spec.split(","):
            item = item.strip()
            if not item:
                continue
            left, _, right = item.partition(":")
            a, b = left.strip(), right.strip()
            if a not in CITY_AIRPORTS or b not in CITY_AIRPORTS:
                raise SystemExit(f"未知城市：{item}（须在 flights.CITY_AIRPORTS 内）")
            pairs.append((CITY_AIRPORTS[a], CITY_AIRPORTS[b]))
        return pairs
    return [
        (CITY_AIRPORTS[a], CITY_AIRPORTS[b])
        for a, b in permutations(CITY_AIRPORTS, 2)
    ]


def _write_seed(payload: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)  # 原子替换：刷新中断不会留半截快照


def _check(path: Path) -> int:
    today = date.today()
    win = season_window(today)
    seed = load_seed(path)
    nxt = next_refresh_date(today)
    print(f"今天          : {today.isoformat()}")
    print(f"当前航季      : {win.label}（{win.valid_from} → {win.valid_until}）")
    print(f"下次换季刷新  : {nxt.isoformat()}")
    if seed is None:
        print(f"快照          : 缺失或为空（{path}）")
        print("结论          : 需要刷新（exit 1）")
        return 1
    print(f"快照航季      : {seed.season or '未标注'}")
    print(f"快照有效期至  : {seed.valid_until}")
    print(f"航线数/班次数 : {seed.route_count} / {seed.flight_count}")
    if seed.is_stale(today):
        print("结论          : 已跨季，需要刷新（exit 1）")
        return 1
    print("结论          : 本季新鲜（exit 0）")
    return 0


async def _refresh(
    path: Path,
    api_key: str,
    *,
    day: str,
    pairs: list[tuple[str, str]],
    max_calls: int,
    sleep_s: float,
    force: bool,
    dry_run: bool,
) -> int:
    existing = load_seed(path)
    routes: dict[str, list[dict]] = {}
    if existing is not None and not force:
        for key, options in existing.routes.items():
            routes[key] = [
                {
                    "flight_no": o.flight_no,
                    "dep": o.dep_time.strftime("%H:%M"),
                    "arr": o.arr_time.strftime("%H:%M"),
                    "duration_minutes": o.duration_minutes,
                }
                for o in options
            ]
    todo = [p for p in pairs if force or f"{p[0]}|{p[1]}" not in routes]
    budget = min(len(todo), max_calls) if max_calls > 0 else len(todo)
    print(
        f"目标航线 {len(pairs)} 个，待查 {len(todo)} 个，本次实际调用 {budget} 次，"
        f"预估成本 ¥{budget * COST_PER_CALL_CNY:.2f}"
    )
    if dry_run:
        print("--dry-run：不发起任何请求")
        return 0
    if budget == 0:
        print("无待查航线（增量已完成；要重拉加 --force）")
        return 0

    win = season_window(date.fromisoformat(day))
    unparsed = 0
    empty = 0
    filled = 0
    aborted = False
    async with httpx.AsyncClient(
        timeout=30.0,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "X-API-Key": api_key,
        },
    ) as client:
        for idx, (dep, arr) in enumerate(todo[:budget], start=1):
            key = f"{dep}|{arr}"
            try:
                text, fatal = await _call_mcp(client, api_key, dep, arr, day)
            except Exception:  # noqa: BLE001 — 单条失败不中断整轮
                logger.warning("查询失败 %s→%s", dep, arr, exc_info=True)
                empty += 1
                continue
            if fatal:
                print(f"致命错误，停止：{text}")
                aborted = True
                break
            rows = _rows_from_text(text or "")
            options = _to_options(rows) if rows else []
            if options:
                routes[key] = options
                filled += 1
            elif rows is None:
                # 解析不出：落原始响应，人工核对，绝不猜
                unparsed += 1
                RAW_DIR.mkdir(parents=True, exist_ok=True)
                (RAW_DIR / f"{dep}_{arr}.txt").write_text(
                    text or "", encoding="utf-8"
                )
                logger.warning("无法解析 %s→%s，原始响应已存盘", dep, arr)
            else:
                routes[key] = []  # 该航线无直飞：记负结果，增量不再重查
                empty += 1
            if idx % 25 == 0:
                print(f"  进度 {idx}/{budget}（有班次 {filled} / 无直飞 {empty}）")
            if sleep_s > 0:
                await asyncio.sleep(sleep_s)

    payload = {
        "season": win.label,
        "valid_from": win.valid_from.isoformat(),
        "valid_until": win.valid_until.isoformat(),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "variflight-mcp",
        "query_date": day,
        "airports": CITY_AIRPORTS,
        "routes": routes,
    }
    if aborted and not routes:
        print("未写入快照：本轮没有任何有效数据（检查 API Key 与余额后重跑）")
        return 2
    _write_seed(payload, path)
    with_flights = sum(1 for v in routes.values() if v)
    print(
        f"完成：写入 {path}\n"
        f"  航线 {len(routes)} 个（有班次 {with_flights}，无直飞 {empty}，"
        f"解析失败 {unparsed}）\n"
        f"  航季 {win.label}（{win.valid_from} → {win.valid_until}）"
    )
    return 0


def _force_utf8_stdout() -> None:
    """Windows 管道默认 GBK：统一按 UTF-8 输出，免得 ¥ 之类字符直接炸掉。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdout()
    parser = argparse.ArgumentParser(description="全国航班时刻快照刷新")
    parser.add_argument("--check", action="store_true", help="只检查是否需刷新")
    parser.add_argument("--refresh", action="store_true", help="执行刷新（会花钱）")
    parser.add_argument("--api-key", default="", help="VariFlight API Key")
    parser.add_argument("--date", default="", help="查询日期 YYYY-MM-DD（默认 +7 天）")
    parser.add_argument(
        "--pairs", default="", help="限定城市对，如 北京:西安,上海:成都"
    )
    parser.add_argument("--max-calls", type=int, default=0, help="本次调用上限")
    parser.add_argument("--sleep", type=float, default=0.3, help="每次调用间隔秒")
    parser.add_argument("--force", action="store_true", help="忽略增量，全量重拉")
    parser.add_argument("--dry-run", action="store_true", help="只算成本不发请求")
    parser.add_argument("--seed", default=str(SEED_PATH), help="快照路径")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(message)s",
    )
    path = Path(args.seed)
    if args.check or not args.refresh:
        return _check(path)

    api_key = args.api_key.strip() or ""
    if not api_key:
        import os

        api_key = os.environ.get("VARIFLIGHT_API_KEY", "").strip()
    if not api_key:
        parser.error("--refresh 需要 --api-key 或环境变量 VARIFLIGHT_API_KEY")

    day = args.date or (date.today() + timedelta(days=7)).isoformat()
    try:
        date.fromisoformat(day)
    except ValueError:
        parser.error(f"--date 非法：{day}")

    return asyncio.run(
        _refresh(
            path,
            api_key,
            day=day,
            pairs=_city_pairs(args.pairs or None),
            max_calls=args.max_calls,
            sleep_s=args.sleep,
            force=args.force,
            dry_run=args.dry_run,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
