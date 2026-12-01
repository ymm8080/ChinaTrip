# -*- coding: utf-8 -*-
"""R63：0 距离打车段（taxi-board 插卡后清零字段被 _options_detail 重算捞回）
按 legs.py 同款 0.05 闸清零——真实短途起步价口径不变；taxi_leg_min(0)=0 锁定。"""

from app.services.agent.plan import PlanningAgent  # noqa: F401  (module import sanity)
from app.services.itinerary.fares import estimate_taxi_fare
from app.services.itinerary.legs import _options_detail
from app.services.itinerary.models import GeoPoint, VisitItem
from app.services.itinerary.rules import taxi_leg_min


def test_positive_km_keeps_base_fare():
    assert estimate_taxi_fare("上海", 1.0) == 14  # 起步价（原口径）
    assert estimate_taxi_fare("北京", 10) == 29


def test_taxi_leg_min_zero_is_zero():
    assert taxi_leg_min(0) == 0


def _v(item_id, name, lon, lat):
    return VisitItem(
        item_id=item_id,
        name=name,
        city="北京",
        day=1,
        category="attraction",
        duration_minutes=60,
        location=GeoPoint(lon=lon, lat=lat),
    )


def test_options_detail_zero_km_taxi_cost_is_zero():
    a = _v("a", "酒店晨卡锚", 116.3975, 39.9087)
    b = _v("b", "前门大街北口", 116.3975, 39.9087)  # 同点（taxi-board 清零形态）
    br = {"taxi_km": 0, "taxi_minutes": 0, "rush": 0, "board": 0}
    opts = [{}]
    detail = _options_detail(a, b, br, opts, None, "北京")
    assert opts[0]["taxi_cost"] == 0
    assert detail["taxi_cost"] == 0


def test_options_detail_real_km_keeps_fare():
    a = _v("a", "A", 116.3975, 39.9087)
    b = _v("b", "B", 116.3975, 39.9087)
    br = {"taxi_km": 1.2, "taxi_minutes": 8, "rush": 0, "board": 0}
    opts = [dict(taxi_km=1.2, taxi_minutes=8)]
    _options_detail(a, b, br, opts, GeoPoint(lon=116.3975, lat=39.9087), "北京")
    assert opts[0]["taxi_cost"] == 13  # 北京起步价（原口径）


def test_seam_source_gates_untouched():
    """回归哨：R59b 的源码门测试不因本文件变化漂移。"""
    import io as _io
    import os as _os
    from pathlib import Path as _Path

    # 缺省走本仓根（跨平台），R63_REPO 仍可显式覆盖
    root = _os.environ.get("R63_REPO", str(_Path(__file__).resolve().parents[1]))
    src = _io.open(
        _os.path.join(root, "app", "services", "agent", "plan.py"), encoding="utf-8"
    ).read()
    assert "def _cand_name_hits_musts(" in src
    assert "def _must_removal_blocker(" in src
