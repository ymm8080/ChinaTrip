# -*- coding: utf-8 -*-
"""批量状态翻转的类级池底线闸（2026-12-04 R84 坏池写侧）。

R8b/11-23 坏池事故的写侧根因：ops 裸 SQL 作用域级翻转（整 source 置
inactive）autocommit 落库，复活靠事后按 bak 表回灌——两步之间整城
active 供给可被抽空（11-23 单日 882 行翻转在案），读侧 READ COMMITTED
立即可见 → 空池退化盘。按来源/前缀嗅探放行是硬编码个案；本闸用类级
谓词「翻转后受影响城市的 active 数」在**同一事务内**校验，破线即回滚，
机制上禁止任何一次批量翻转把城市供给池掏空。
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

from sqlalchemy import func

from app.models import Poi

logger = logging.getLogger(__name__)

#: 城市 active 供给底线：翻转后低于此数视为坏池。头部城市正常数百至
#: 数千行；50 足以拦住「整城抽空/整源退役」又放行小城镇正常清理。
MIN_CITY_ACTIVE_FLOOR = 50


class PoolFloorBreach(RuntimeError):
    """批量翻转会把受影响城市的 active 供给池打到线下——事务已回滚。"""


def assert_pool_floor(
    counts: dict[str, int], floor: int = MIN_CITY_ACTIVE_FLOOR
) -> None:
    """类级池底线判定（纯函数）：任一城市 active 跌破底线即抛 PoolFloorBreach。"""
    bad = {c: int(n) for c, n in counts.items() if int(n) < floor}
    if bad:
        raise PoolFloorBreach("pool floor %d breached: %s" % (floor, bad))


def flip_status_guarded(
    factory,
    poi_ids: Iterable[Any],
    to_status: str,
    *,
    floor: int = MIN_CITY_ACTIVE_FLOOR,
) -> int:
    """单事务批量翻转 ``status`` + 类级池底线校验。

    受影响城市（按被翻转行自身的 city 值）逐一数 active（status 为空或
    'active'，与 ``top_pois_in_city`` 读池同口径）；任一跌破 ``floor``
    → 回滚并抛 ``PoolFloorBreach``。返回实际改动的行数；空 ids 直接
    返回 0（不触库）。批量退役/复活一律走此闸，不再裸 UPDATE。
    """
    ids = list(poi_ids)
    if not ids:
        return 0
    with factory() as session:
        rows = session.query(Poi).filter(Poi.id.in_(ids)).all()
        touched: set[str] = set()
        changed = 0
        for row in rows:
            if (row.status or "active") != to_status:
                row.status = to_status
                row.updated_at = func.now()
                changed += 1
            city = str(row.city or "").strip()
            if city:
                touched.add(city)
        session.flush()
        counts = {
            city: int(
                session.query(func.count(Poi.id))
                .filter(
                    Poi.city == city,
                    (Poi.status.is_(None)) | (Poi.status == "active"),
                )
                .scalar()
                or 0
            )
            for city in sorted(touched)
        }
        try:
            assert_pool_floor(counts, floor)
        except PoolFloorBreach:
            session.rollback()
            logger.warning(
                "poi_pool_guard: rollback flip of %d rows -> %r, counts=%s",
                len(ids),
                to_status,
                counts,
            )
            raise
        session.commit()
    return changed
