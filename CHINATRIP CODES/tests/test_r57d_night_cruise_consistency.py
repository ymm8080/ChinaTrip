# -*- coding: utf-8 -*-
"""R57d/R57e：夜游/游船谓词单一事实源（itinerary/solver.night_cruise_signal）
一致性守门 + 引擎缝 day1 出发时刻 brief 源接线门。

- plan._cand_is_night_cruise（dict 形态，legacy 选点/收尾桶）与
  solver.is_night_cruise_item（VisitItem 形态，CP-SAT 入场闸豁免）必须
  同判（真值表钉住，含互斥/反例）。
- live.py 池外补扫的词元组必须从单一事实源导入（本地副本不得回潮）。
- plan.py 重复定义（合并残留死代码陷阱）守门：恰好一处。
- 引擎缝 day1 出发时刻 brief 优先解析（R60 挂账①）+ api start 缝透传。
"""

from app.services.agent.plan import _cand_is_night_cruise
from app.services.itinerary import GeoPoint, VisitItem
from app.services.itinerary.solver import (
    NIGHT_CRUISE_NAME_MARKS,
    is_night_cruise_item,
)

# 真值表：(name, opening_hours, best_visit_time, expect)
# 覆盖：夜航段直认 / bvt=evening+hours 佐证 / 日间船反例（西湖外事游船
# 形态）/ 无夜档纯名命中不收 / 演出互斥 / bvt=show 互斥。
TRUTH_TABLE = [
    ("黄浦江游览(十六铺码头)", "日游11:00-17:45；夜游18:00-21:00", "any", True),
    ("黄浦江游览(十六铺码头)", "", "night", True),
    ("秦淮河画舫夜游", "", "night", True),
    ("西湖外事游船", "08:00-17:00", "evening", False),
    ("北海公园游船", "", "any", False),
    ("东方明珠码头游览", "", "any", False),
    ("浦江游览", "", "show", False),
]


def _plan_verdict(name, hours, bvt):
    return _cand_is_night_cruise(
        {"name": name, "opening_hours": hours, "best_visit_time": bvt}
    )


def _solver_verdict(name, hours, bvt):
    item = VisitItem(
        item_id="t",
        name=name,
        day=1,
        seq=1,
        category="attraction",
        city="上海",
        opening_hours=hours,
        best_visit_time=bvt,
        location=GeoPoint(lon=121.49, lat=31.24),
    )
    return is_night_cruise_item(item)


def test_plan_and_solver_night_cruise_predicates_agree():
    for name, hours, bvt, expect in TRUTH_TABLE:
        p = _plan_verdict(name, hours, bvt)
        s = _solver_verdict(name, hours, bvt)
        assert p == expect, "plan verdict %s for %r" % (p, name)
        assert s == expect, "solver verdict %s for %r" % (s, name)


def test_plan_predicate_has_single_definition():
    """合并残留守门：plan.py 里 _cand_is_night_cruise 定义恰好一处
    （曾出现两段逐字节相同的定义+词元组，第二段遮蔽第一段=死代码陷阱）。"""
    import io
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = io.open(
        os.path.join(root, "app", "services", "agent", "plan.py"),
        encoding="utf-8",
    ).read()
    assert src.count("def _cand_is_night_cruise") == 1


def test_live_sweep_sources_marks_from_single_source():
    """live.py 池外补扫的词元组改为从单一事实源（itinerary/solver）导入
    （R57d 统一），本地副本不得回潮。"""
    import io
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    live_src = io.open(
        os.path.join(root, "app", "services", "trip_solver", "live.py"),
        encoding="utf-8",
    ).read()
    assert "NIGHT_CRUISE_NAME_MARKS as _NC_NAME_MARKS" in live_src, (
        "live sweep must import the shared marks"
    )
    assert "_NC_NAME_MARKS = (" not in live_src, "local marks copy crept back"


def test_marks_single_source_matches_legacy_shape():
    """词元组内容与历史形态一致（防统一时丢词素）：游船/游轮/游艇/夜游/
    浦江游览/黄浦江游。"""
    assert NIGHT_CRUISE_NAME_MARKS == (
        "游船",
        "游轮",
        "游艇",
        "夜游",
        "浦江游览",
        "黄浦江游",
    )


def test_engine_seam_day1_start_reads_brief():
    """R60 挂账①：引擎缝 day1 出发时刻解析补 brief 源（brief 优先、
    preferences 兜底）——"LEAVE HOTEL ON 11AM" 形态不再静默失效。"""
    import io
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    live_src = io.open(
        os.path.join(root, "app", "services", "trip_solver", "live.py"),
        encoding="utf-8",
    ).read()
    api_src = io.open(
        os.path.join(root, "app", "api", "plan.py"),
        encoding="utf-8",
    ).read()
    assert 'for _src in (brief or "", preferences or ""):' in live_src
    assert 'brief: str = "",' in live_src
    assert 'brief=request.brief or "",' in api_src
