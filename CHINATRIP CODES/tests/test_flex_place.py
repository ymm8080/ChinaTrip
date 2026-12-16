"""时长收缩 / 30 分钟容忍（2026-11-16 用户拍板；2026-12-04 收口政策更新）。

口径：
- 非强约束景点（非演出/宴会/交通/餐宿、非用户钉住）60<d<90 可缩 1-15 分钟、
  d≥90 可缩 15-30 分钟；
- 与硬锚差 ≤30 分钟可接受，只吃下一站车程缓冲；
- 2026-12-04 用户拍板「有空档就排在景点后面，不排景点前面」：收缩落位
  保持探针最早可行档前排，余量留在卡后——不再贴下一站硬锚倒排收口。
"""

from __future__ import annotations

import datetime as dt

from app.services.agent import plan as plan_mod
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem

BUND = GeoPoint(lon=121.4903, lat=31.2398)
MUSEUM = GeoPoint(lon=121.4756, lat=31.2283)
ZHUJIAJIAO = GeoPoint(lon=121.04651, lat=31.10365)
YUYUAN = GeoPoint(lon=121.49131, lat=31.22713)


def _item(
    item_id: str,
    name: str,
    start: str | None,
    end: str | None,
    *,
    dur: int = 60,
    category: str = "sight",
    pinned: bool = False,
    location: GeoPoint | None = None,
    opening_hours: str | None = None,
    poi_id: str | None = None,
) -> VisitItem:
    return VisitItem(
        item_id=item_id,
        name=name,
        category=category,
        city="上海",
        day=1,
        duration_minutes=dur,
        start_time=dt.time.fromisoformat(start) if start else None,
        end_time=dt.time.fromisoformat(end) if end else None,
        pinned=pinned,
        location=location,
        opening_hours=opening_hours,
        poi_id=poi_id,
    )


def _plan(*items: VisitItem) -> tuple[ItineraryPlan, DayPlan]:
    day = DayPlan(day=1, base_city="上海", items=list(items))
    plan = ItineraryPlan(itinerary_id="it-flex", cities=["上海"], days=[day])
    return plan, day


def test_shrink_band_matches_user_rule() -> None:
    def band(dur: int, **kw) -> tuple[int, int]:
        return plan_mod._shrink_band(_item("v1", "点", None, None, dur=dur, **kw))

    assert band(75) == (1, 15)
    assert band(89) == (1, 15)
    assert band(90) == (15, 30)
    # 2026-11-17 用户拍板「d>=120 -> above 30」：两小时以上上限放到 60
    assert band(120) == (15, 60)
    assert band(210) == (15, 60)
    assert band(60) == (0, 0)
    assert band(45) == (0, 0)
    # 强约束面不缩：用户钉住 / 演出 / 餐 / 宿
    assert band(120, pinned=True) == (0, 0)
    assert band(120, category="show") == (0, 0)
    assert band(120, category="food") == (0, 0)
    assert band(120, category="hotel") == (0, 0)


def test_place_with_flex_shrinks_to_anchor() -> None:
    """豫园 90 分钟、16:30 闭园：15:08-16:23 按 75 分钟收口。

    2026-12-04 政策：收缩落位取探针最早可行档（朱家角 47km 外，探针等
    其车程缓冲后 15:08 开场），不再贴 16:30 闭园倒排——余量留在卡后
    （16:23 收尾 → 17:00 外滩前还有空档），不丢在景点前面。
    """
    plan, day = _plan(
        _item(
            "v47",
            "上海博物馆",
            "09:00",
            "12:00",
            dur=180,
            category="museum",
            pinned=True,
            location=MUSEUM,
        ),
        _item(
            "food-lunch-ph-d1",
            "午饭（自由安排）",
            "12:00",
            "13:00",
            dur=60,
            category="food",
        ),
        _item(
            "v49",
            "朱家角镇",
            "13:03",
            "14:03",
            dur=60,
            pinned=True,
            location=ZHUJIAJIAO,
        ),
        _item(
            "v46",
            "外滩",
            "17:00",
            "19:00",
            dur=120,
            category="nature",
            pinned=True,
            location=BUND,
        ),
    )
    visit = _item(
        "v1",
        "豫园",
        None,
        None,
        dur=90,
        category="park",
        location=YUYUAN,
        opening_hours="周二至周日 09:00-16:30(16:00停止入馆)",
    )
    placed = plan_mod._place_with_flex(plan, day, visit)
    assert placed is not None
    start, dur, note = placed
    assert (start // 60, start % 60) == (15, 8)
    assert dur == 75
    assert "90→75" in note
    # 新政策断言：卡后仍有空档（16:23 收尾 < 17:00 外滩锚），且不再贴锚
    assert start + dur < 17 * 60


def test_place_with_flex_snap_respects_entry_cap() -> None:
    """收缩探针的最早可行档本身不得越过白天入场闸（2026-11-17 上海中心
    大厦案；2026-12-04 起闸由探针 `_probe_visit_slot` 的 cap 终审直接把守
    ——不再有「贴锚收口起点」需要二次防越闸）。120 分钟大点后在傍晚硬
    锚前按 65 分钟收口，探针最早档 15:00 开场（≤16:00 帽），余量留在卡后。
    """
    plan, day = _plan(
        _item("v0", "上午大块", "09:00", "14:30", dur=330, pinned=True),
        _item(
            "v2",
            "夜档",
            "17:15",
            "21:00",
            dur=225,
            category="nature",
            pinned=True,
        ),
    )
    visit = _item(
        "v9",
        "上海中心大厦",
        None,
        None,
        dur=125,
        category="viewpoint",
        poi_id="tower",
        opening_hours="周一至周日 08:30-22:00 最晚进入21:30",
    )
    placed = plan_mod._place_with_flex(plan, day, visit)
    assert placed is not None
    start, dur, note = placed
    # 探针最早可行档 15:00（上午大块 widened 墙 15:00 后），≤ 大点帽 16:00
    assert (start // 60, start % 60) == (15, 0)
    assert dur == 65
    assert "125→65" in note
    # 新政策断言：卡后留空档（16:05 收尾 < 17:15 夜档锚）
    assert start + dur < 17 * 60 + 15


def test_place_with_flex_tolerates_within_30_minutes() -> None:
    """差 25 分钟（≤30）：不缩时长，贴着下一站前沿顺排。"""
    plan, day = _plan(
        _item("v0", "晨点", "08:30", "12:00", dur=210, pinned=True),
        _item("v1", "前站", "13:30", "15:00", dur=90, pinned=True),
        _item("v2", "后站", "16:55", "21:00", dur=245, pinned=True),
    )
    visit = _item("v9", "豫园", None, None, dur=80, category="park", location=YUYUAN)
    placed = plan_mod._place_with_flex(plan, day, visit)
    assert placed is not None
    start, dur, note = placed
    assert (start // 60, start % 60) == (15, 30)
    assert dur == 80
    assert "容忍" in note


def test_place_with_flex_refuses_hard_item() -> None:
    """用户钉住的卡不缩不容忍：放不下就返回 None（原计划不动）。"""
    plan, day = _plan(
        _item("v0", "晨点", "08:30", "12:00", dur=210, pinned=True),
        _item("v1", "前站", "13:30", "15:00", dur=90, pinned=True),
        _item("v2", "后站", "16:55", "21:00", dur=245, pinned=True),
    )
    visit = _item(
        "v9", "豫园", None, None, dur=80, category="park", location=YUYUAN, pinned=True
    )
    assert plan_mod._place_with_flex(plan, day, visit) is None


def test_free_slot_goes_after_site_not_before() -> None:
    """北京 Day1 实录回归（2026-12-04 用户令「有空档排景点后面」）。

    午饭 12:45 收尾、锚定晚饭 17:00，圆明园 300→240 分钟收缩落位必须
    紧贴午饭后的最早可行档开场（12:45）——旧口径贴锚倒排会把开场推到
    13:00（晚饭前沿−时长），空档丢在景点前面；新口径余量全部留在景点
    后面（16:45 收尾 → 17:00 晚饭）。
    """
    plan, day = _plan(
        _item("v0", "晨点", "08:30", "11:45", dur=195, pinned=True, location=MUSEUM),
        _item(
            "food-lunch-ph-d1",
            "午饭（自由安排）",
            "11:45",
            "12:45",
            dur=60,
            category="food",
        ),
        _item(
            "food-dinner-real-d1",
            "晚饭（圆明园商圈）",
            "17:00",
            "18:30",
            dur=90,
            category="food",
            pinned=True,
            location=GeoPoint(lon=121.4930, lat=31.2280),
        ),
    )
    visit = _item(
        "v1",
        "圆明园",
        None,
        None,
        dur=300,
        category="park",
        location=YUYUAN,
        opening_hours="周一至周日 07:00-19:00",
    )
    placed = plan_mod._place_with_flex(plan, day, visit)
    assert placed is not None
    start, dur, note = placed
    # 收缩后 240 分钟，紧贴午饭尾（12:45）开场
    assert dur == 240
    assert "300→240" in note
    assert (start // 60, start % 60) == (12, 45), (
        f"景点应紧贴午饭后排，实得 {start // 60:02d}:{start % 60:02d}"
    )
    # 空档在景点后面：16:45 收尾，晚饭锚 17:00 前留余量
    assert start + dur < 17 * 60
