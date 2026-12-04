# -*- coding: utf-8 -*-
"""R71b 城市名写入面归一：候选构建器/请求入口/site_cities 写入点统一规范形。

背景（2026-11-30 西安确认卡两组 + h5_state.db 取证 81 存量会话 site_cities
混写、2 会话行程卡城市混写）：库行「西安市」与引擎/用户串「西安」并存。
读侧分组归一（R71，test_site_list_confirm）已上线；本轮把写入面也收口——
行程卡 item.city、site_cities 值、目的地列表/城天数键不再产生新混写。
"""

from pathlib import Path

from app.api.plan import PlanStartRequest
from app.services.itinerary.models import canonical_city
from app.services.trip_orchestrator.rounds import _canonical_city
from app.services.trip_solver.live import _row_to_candidate

_APP = Path(__file__).resolve().parents[1] / "app"


def test_canonical_city_basics():
    assert canonical_city("西安市") == "西安"
    assert canonical_city("西安") == "西安"
    assert canonical_city(" 北京市 ") == "北京"
    assert canonical_city(None) == ""
    assert canonical_city("") == ""
    assert canonical_city("杭州") == "杭州"


def test_rounds_alias_delegates_to_models():
    """R71 的确认卡分组助手与写入面共享同一实现（不回潮成第二份）。"""
    for s in ("西安市", "西安", "北京市", "", None):
        assert _canonical_city(s) == canonical_city(s)


def test_row_to_candidate_canonicalizes_row_city():
    """求解器候选（→行程卡）从库行拿城市时归一——混写不再进卡面。"""
    row = {
        "name": "秦始皇兵马俑博物馆",
        "city": "西安市",
        "category": "attraction",
        "rating": 4.8,
    }
    cand = _row_to_candidate("c1", row, kind="requested")
    assert cand.city == "西安"
    # 无城市行保持 None（不空串化）
    assert _row_to_candidate("c2", {"name": "无城卡"}, kind="fill").city is None


def test_plan_start_request_canonicalizes_cities_and_city_days():
    """API 入口：目的地列表与每城天数键在边界归一（引擎/legacy 同源派生）。"""
    req = PlanStartRequest(
        cities=["西安市", "北京"], city_days={"西安市": 2, "北京市": 3}
    )
    assert req.cities == ["西安", "北京"]
    assert req.city_days == {"西安": 2, "北京": 3}
    assert PlanStartRequest().cities is None
    assert PlanStartRequest().city_days is None


def test_source_pins_writers_canonicalize():
    """写入面结构锚：site_cities 三处写入/候选构建器/快照入口不得回潮。"""
    agent_src = (_APP / "services" / "agent" / "plan.py").read_text(encoding="utf-8")
    assert "resolved = canonical_city(" in agent_src
    assert agent_src.count("name: canonical_city(city)") == 2
    live_src = (_APP / "services" / "trip_solver" / "live.py").read_text(
        encoding="utf-8"
    )
    assert 'city=(canonical_city(row.get("city")) or None),' in live_src
    assert "cities = [canonical_city(c) for c in cities]" in live_src
