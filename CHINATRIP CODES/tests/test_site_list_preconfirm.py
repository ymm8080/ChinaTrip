"""生成前景点清单确认轮（preconfirm fast path，2026-12-04 用户令「PLANNING
ENGINE RUNS 3 MINUTES TO RESPOND SITE CANDIDATES LIST FOR EACH CITY — FIX」）。

开局带 confirm_sites 不再等首版行程排完（引擎全链 ~3 分钟）才弹各城候选卡：
open_site_list_preconfirm 直接取引擎候选主池（top_pois_in_city）秒级出卡，
用户确认后 _confirm_plan_sites 按 site_list_preconfirm 标记走
_confirm_preplan——定必去 + 未勾预选记排除 → 此刻才跑完整生成。
"""

from __future__ import annotations

import asyncio

from app.services.agent.plan import PlanningAgent, PlanSession

_CITY_ROWS = [
    {
        "name": name,
        "city": "上海",
        "category": "attraction",
        "source": "tripadvisor",
        "tags": ["lp"],
        "_tier": 0,
        "rating": 4.7,
    }
    for name in (
        "上海博物馆",
        "豫园",
        "南京路步行街",
        "外滩",
        "田子坊",
        "城隍庙",
    )
]


class _PreStore:
    def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
        return [dict(r) for r in _CITY_ROWS][:limit]

    def display_names_en(self, names):
        return {}


def _session() -> PlanSession:
    return PlanSession(session_id="s-pre", device_id="d", cities=["上海"], days=1)


def test_preconfirm_opens_fast_from_candidate_pool():
    agent = PlanningAgent.__new__(PlanningAgent)  # 不走重初始化
    agent._poi_details = _PreStore()
    agent._trip_items = None
    agent._wish_bindings = {}
    session = _session()
    assert agent.open_site_list_preconfirm(session) is True
    assert session.state == "site_confirm"
    assert session.pending_sites_source == "plan"
    assert session.site_list_preconfirm is True
    assert session.plan is None
    # 预选=每城容量（1 天 × 4），其余进「未纳入」备选
    assert session.pending_sites == ["上海博物馆", "豫园", "南京路步行街", "外滩"]
    assert session.pending_site_alts == {"上海": ["田子坊", "城隍庙"]}
    assert session.history[-1].role == "assistant"


def test_preconfirm_confirm_runs_generation_once_with_picks():
    agent = PlanningAgent.__new__(PlanningAgent)
    agent._poi_details = _PreStore()
    agent._trip_items = None
    agent._wish_bindings = {}
    session = _session()
    assert agent.open_site_list_preconfirm(session) is True

    calls: list[tuple[list, list]] = []

    async def fake_generate(session, *a, **k):
        calls.append((list(session.must_visits), list(session.avoid_sites)))
        session.state = "ready"
        return session

    agent._generate_v0 = fake_generate  # type: ignore[method-assign]

    session, reply, _change = asyncio.run(
        agent.confirm_sites(
            session, ["上海博物馆", "城隍庙"], extra={"上海": ["城隍庙"]}
        )
    )
    # 确认名单整份进必去（手填补点同权），未勾的预选点记排除
    assert calls, "generation must run exactly once at confirm time"
    assert calls[0][0] == ["上海博物馆", "城隍庙"]
    assert calls[0][1] == ["豫园", "南京路步行街", "外滩"]
    assert session.site_list_preconfirm is False
    assert session.sites_confirmed is True
    assert session.pending_sites == []
    assert "已按你确认的景点生成行程" in reply


def test_preconfirm_flag_survives_session_roundtrip():
    agent = PlanningAgent.__new__(PlanningAgent)
    agent._poi_details = _PreStore()
    agent._trip_items = None
    agent._wish_bindings = {}
    session = _session()
    assert agent.open_site_list_preconfirm(session) is True
    restored = PlanSession.model_validate_json(session.model_dump_json())
    assert restored.site_list_preconfirm is True
    assert restored.pending_sites == session.pending_sites
