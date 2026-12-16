"""段间交通班次号（2026-12-07 用户四条令）纯逻辑测试：
- 默认交通工具按距离闸（>600km 飞机 / ≤600km 火车）；
- 中午规则定日（>12:00 离开城末日 / <12:00 到达城首日）；
- 班次号格式识别；缺坐标/缺日窗不猜。
"""

from __future__ import annotations

import asyncio
from datetime import time
from time import monotonic

from app.services.itinerary.models import DayPlan, ItineraryPlan, TransferItem
from app.services.trip_solver.user_leg_numbers import (
    apply_user_leg_numbers,
    default_mode_by_distance,
    detect_kind,
    target_day,
)


def test_detect_kind():
    assert detect_kind("G1") == "train"
    assert detect_kind("d123") == "train"
    assert detect_kind("MU511") == "flight"
    assert detect_kind("CA1234") == "flight"
    assert detect_kind("???") == ""


def test_default_mode_by_distance():
    # 北京→上海 ~1070km 飞机；上海→杭州 ~165km 火车
    assert default_mode_by_distance("北京", "上海") == "flight"
    assert default_mode_by_distance("上海", "杭州") == "train"
    # 缺坐标保守火车，不猜飞机
    assert default_mode_by_distance("不存在的城市X", "也不存在Y") == "train"


def test_target_day_noon_rule():
    windows = {
        "北京": (1, 2),
        "上海": (3, 5),  # 离开城=上海, 到达城=北京
    }
    # 出发 09:00 < 12:00 → 到达城（北京）第一天 = 1
    assert (
        target_day(
            from_city="上海",
            to_city="北京",
            dep_time=time(9, 0),
            windows=windows,
            fallback_day=4,
        )
        == 1
    )
    # 出发 17:30 > 12:00 → 离开城（上海）最后一天 = 5
    assert (
        target_day(
            from_city="上海",
            to_city="北京",
            dep_time=time(17, 30),
            windows=windows,
            fallback_day=2,
        )
        == 5
    )
    # 恰好 12:00 算下午 → 离开城末日
    assert (
        target_day(
            from_city="上海",
            to_city="北京",
            dep_time=time(12, 0),
            windows=windows,
            fallback_day=1,
        )
        == 5
    )


def test_target_day_missing_window_falls_back():
    assert (
        target_day(
            from_city="X",
            to_city="Y",
            dep_time=time(18, 0),
            windows={},
            fallback_day=3,
        )
        == 3
    )


class _CountTrain:
    def __init__(self, *, slow: bool = False):
        self.calls = 0
        self.slow = slow

    async def search(self, from_city, to_city, date):
        from app.services.trains import TrainOption

        self.calls += 1
        if self.slow:
            await asyncio.sleep(5)
        return [
            TrainOption(
                train_no="G123",
                dep_time=time(9, 0),
                arr_time=time(12, 0),
                duration_minutes=180,
                from_station="北京南",
                to_station="上海虹桥",
                from_city=from_city,
                to_city=to_city,
                date=date,
            )
        ]


class _CountFlight:
    def __init__(self):
        self.calls = 0

    async def search(self, from_city, to_city, date):
        self.calls += 1
        return []


def _long_leg_plan():
    """北京→上海（>600km 默认航班表）上放一条无号结构腿。"""
    leg = TransferItem(
        item_id="xfer-1",
        day=1,
        seq=1,
        from_city="北京",
        to_city="上海",
        mode="flight",
        start_time=time(17, 0),
        end_time=time(20, 0),
        duration_minutes=180,
    )
    return ItineraryPlan(
        itinerary_id="it-uln-perf",
        cities=["北京", "上海"],
        days=[DayPlan(day=1, base_city="北京", items=[leg])],
    ), leg


def test_known_number_format_skips_impossible_table():
    # 长途默认查航班表，但 G123 只能是火车号——不应再白跑一趟航班表。
    plan, _ = _long_leg_plan()
    trains, flights = _CountTrain(), _CountFlight()
    asyncio.run(
        apply_user_leg_numbers(
            plan,
            leg_numbers=["G123"],
            cities=["北京", "上海"],
            city_days={"北京": 1, "上海": 1},
            origin_days=0,
            days=2,
            start_date="2026-12-14",
            trains=trains,
            flights=flights,
        )
    )
    assert trains.calls == 1
    assert flights.calls == 0
    assert plan.days[0].items[0].train_no == "G123"


def test_budget_stops_lookup_and_discloses():
    plan, _ = _long_leg_plan()
    started = monotonic()
    notes = asyncio.run(
        apply_user_leg_numbers(
            plan,
            leg_numbers=["G123"],
            cities=["北京", "上海"],
            city_days={"北京": 1, "上海": 1},
            origin_days=0,
            days=2,
            start_date="2026-12-14",
            trains=_CountTrain(slow=True),
            flights=_CountFlight(),
            deadline=monotonic() + 0.2,
        )
    )
    assert monotonic() - started < 2.0
    assert plan.days[0].items[0].train_no is None  # 预算截断不得凭空造号
    assert any("未查完" in str(n) for n in notes)
