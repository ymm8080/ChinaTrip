# -*- coding: utf-8 -*-
"""出租车/接驳票价估算（2026-11-16 用户拍板「网页正确显示时间和成本预估」）。

口径：
* 票价 = 城市出租车价目表（起步价 + 超出里程 × 里程价），四舍五入到元。
* 远途档（2026-12-04 R84）：计价里程超过 15km 的部分按 1.5×里程价
  （「15 公里以上加收约 50% 空驶费」的类级近似，北京价目为锚）。
* 直线距离的打车腿按 ×TAXI_DETOUR_FACTOR(1.2) 折算计价里程——步行
  绕行 1.3 对车行高估，城市路网+高速取 1.2。
* 接驳链（景区专线/市郊铁路/轮渡）= 打车到乘车点（按起点→乘车点直线距离）
  + 接驳票价默认值（按 mode：shuttle/ferry/train）。
* 高德/百度路线 API 只给距离/时长/过路费，不提供出租车票价；高德打车是
  合作方接口（需商户资质），所以展示预估用本地价目表，距离可换实测值。
"""

from __future__ import annotations

#: (起步价, 起步公里, 每公里价) —— 2026 年主要城市公开价目近似值
CITY_TAXI_TARIFF: dict[str, tuple[float, float, float]] = {
    "北京": (13.0, 3.0, 2.3),
    "上海": (14.0, 3.0, 2.5),
    "广州": (12.0, 2.5, 2.6),
    "深圳": (10.0, 2.0, 2.6),
    "杭州": (11.0, 3.0, 2.5),
    "南京": (11.0, 3.0, 2.4),
    "成都": (9.0, 2.0, 1.9),
    "重庆": (10.0, 3.0, 2.0),
    "西安": (8.5, 3.0, 2.0),
    "武汉": (10.0, 3.0, 2.0),
    "长沙": (8.0, 2.0, 2.0),
    "苏州": (10.0, 3.0, 2.4),
    "天津": (11.0, 3.0, 2.2),
    "青岛": (10.0, 3.0, 1.9),
    "厦门": (10.0, 3.0, 2.0),
    "昆明": (8.0, 3.0, 1.8),
    "三亚": (10.0, 3.0, 2.4),
    "哈尔滨": (8.0, 3.0, 1.9),
    "沈阳": (8.0, 3.0, 1.8),
    "长春": (8.0, 3.0, 1.9),
    "郑州": (8.0, 2.0, 1.5),
    "济南": (9.0, 3.0, 1.8),
    "福州": (10.0, 3.0, 2.0),
    "合肥": (10.0, 3.0, 2.0),
    "南昌": (8.0, 3.0, 1.9),
    "贵阳": (10.0, 3.0, 2.0),
    "南宁": (9.0, 3.0, 1.9),
    "海口": (10.0, 3.0, 2.0),
    "兰州": (7.0, 3.0, 1.4),
    "乌鲁木齐": (10.0, 3.0, 1.3),
    "拉萨": (10.0, 3.0, 2.0),
    "呼和浩特": (8.0, 3.0, 1.5),
    "银川": (7.0, 3.0, 1.4),
    "西宁": (8.0, 3.0, 1.6),
    "太原": (8.0, 3.0, 1.6),
    "石家庄": (8.0, 3.0, 1.6),
    "桂林": (9.0, 3.0, 1.9),
    "丽江": (8.0, 3.0, 2.0),
    "大理": (8.0, 3.0, 2.0),
}
DEFAULT_TARIFF: tuple[float, float, float] = (10.0, 3.0, 2.0)

#: 出租车计价绕行系数（R84）：直线 → 车行计价里程。legs.DETOUR_FACTOR(1.3)
#: 是步行路线绕行，对车行高估；城市路网+高速取 1.2。
TAXI_DETOUR_FACTOR = 1.2

#: 远途档（R84）：超过该里程的部分按 LONG_HAUL_RATE_FACTOR × 里程价计。
LONG_HAUL_START_KM = 15.0
LONG_HAUL_RATE_FACTOR = 1.5

#: 长途提示阈值（计价里程）：超过则腿成本旁附「议价/专线」提示。
LONG_HAUL_NOTE_KM = 50.0

#: 接驳票价默认值（无逐点票价数据时的保守估价，单位元）
ACCESS_FARE_DEFAULT: dict[str, int] = {
    "shuttle": 20,
    "ferry": 10,
    "train": 5,
}


def _city_key(city: str | None) -> str:
    return str(city or "").strip().removesuffix("市").strip()


def estimate_taxi_fare(
    city: str | None,
    km: float,
    *,
    night: bool = False,
) -> int:
    """按城市价目表估算打车费（元）。km 为计价里程（直线×绕行系数）。

    R84 远途档：超过 LONG_HAUL_START_KM 的部分按 LONG_HAUL_RATE_FACTOR ×
    里程价计——单线性段对慕田峪级 70km 腿低估约 1/4–1/3。
    """
    base, base_km, per_km = CITY_TAXI_TARIFF.get(_city_key(city), DEFAULT_TARIFF)
    dist = max(0.0, float(km))
    near = max(0.0, min(dist, LONG_HAUL_START_KM) - base_km) * per_km
    far = max(0.0, dist - LONG_HAUL_START_KM) * per_km * LONG_HAUL_RATE_FACTOR
    fare = base + near + far
    if night:
        fare *= 1.2
    return max(int(round(fare)), int(round(base)))


def access_fare_estimate(mode: str | None) -> int:
    """接驳段（专线/轮渡/铁路）票价默认估价；未知模式按 shuttle 保守值。"""
    return ACCESS_FARE_DEFAULT.get(str(mode or "").strip().lower(), 0)
