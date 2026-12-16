"""生产库指纹闸（2026-12-05 事故防护）。

背景：Docker Desktop 挂掉后 WSL 原生 PG 18 旧快照抢占 localhost:5432，
H5 与十几个定时任务静默连到 4.7k pois 的旧库——天气 casts 停在 10-29，
前端按日期精确匹配不到就留白，用户报障才发现。`ops/db_fingerprint.py`
当时已经能识别旧库（pois<10000），但它只写日志、调用方从不检查 rc，
等于装了检测器没接断路器。

本模块把同样的判定收进应用侧，供启动/作业路径调用：
  * `check_production_db` 返回 (ok, detail, pois_count)，不抛异常；
  * `assert_production_db` 不合格直接抛 `StaleDatabaseError`；
  * 连接失败同样算不合格（宁可不服务，也不静默读旧库）；
  * `DB_GUARD_DISABLE=1` 为测试/CI 逃生舱（无生产库的离线环境）。

阈值口径与 ops/db_fingerprint.py 一致：生产库 pois ≥ 10,000
（2026-11 实况 ~14.4k；旧 WSL 快照 ~4.7k）。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

MIN_PRODUCTION_POIS = 10_000
_DISABLE_ENV = "DB_GUARD_DISABLE"


class StaleDatabaseError(RuntimeError):
    """连到的不是生产库（旧快照 / 空库 / 不可达）。"""


def guard_enabled() -> bool:
    return os.environ.get(_DISABLE_ENV, "").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }


def check_production_db(
    session_factory: Callable[[], Session],
    *,
    min_pois: int = MIN_PRODUCTION_POIS,
) -> tuple[bool, str, int | None]:
    """查 pois 行数判定是否生产库；任何异常都判失败，返回 (ok, detail, count)。"""
    try:
        from sqlalchemy import text

        with session_factory() as session:
            count = session.execute(text("SELECT count(*) FROM pois")).scalar()
    except Exception as exc:  # noqa: BLE001 - 指纹失败必须留痕且判失败
        detail = f"指纹查询失败 {type(exc).__name__}: {str(exc)[:160]}"
        logger.critical("db_guard: %s", detail)
        return False, detail, None

    count = int(count or 0)
    if count < min_pois:
        detail = (
            f"localhost:5432 疑似旧库/空库：pois={count} (<{min_pois})。"
            "生产库在 Docker 容器 chinatripcodes-db-1；"
            "检查 Docker Desktop 与 WSL PG 是否抢占 5432。"
        )
        logger.critical("db_guard: %s", detail)
        return False, detail, count
    return True, f"pois={count} (≥{min_pois})", count


def assert_production_db(
    session_factory: Callable[[], Session],
    *,
    min_pois: int = MIN_PRODUCTION_POIS,
) -> int | None:
    """启动/作业前的硬闸：不合格抛 StaleDatabaseError。返回 pois 行数。"""
    if not guard_enabled():
        logger.warning("db_guard: %s=1，跳过生产库指纹校验（仅测试/CI）", _DISABLE_ENV)
        return None
    ok, detail, count = check_production_db(session_factory, min_pois=min_pois)
    if not ok:
        raise StaleDatabaseError(detail)
    logger.info("db_guard: ok——%s", detail)
    return count
