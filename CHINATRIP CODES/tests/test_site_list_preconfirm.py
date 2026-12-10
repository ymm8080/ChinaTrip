"""生成前景点清单确认轮（preconfirm fast path，2026-12-04 用户令「PLANNING
ENGINE RUNS 3 MINUTES TO RESPOND SITE CANDIDATES LIST FOR EACH CITY — FIX」）。

开局带 confirm_sites 不再等首版行程排完（引擎全链 ~3 分钟）才弹各城候选卡：
open_site_list_preconfirm 直接取引擎候选主池（top_pois_in_city）秒级出卡，
用户确认后 _confirm_plan_sites 按 site_list_preconfirm 标记走
_confirm_preplan——定必去 + 未勾预选记排除 → 此刻才跑完整生成。
"""

from __future__ import annotations

import asyncio

from app.api.plan import _site_capacity_payload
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
    # 2026-12-10 用户令「预选不是必去心愿单」：必去/心愿单只收手工点选
    # （手填/未纳入点选）/心愿/点名——默认预选只是普通候选；显式点掉的
    # 预选仍记排除
    assert calls, "generation must run exactly once at confirm time"
    assert calls[0][0] == ["城隍庙"]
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


# --- 2026-12-06：上海 3 天卡面出 15 个（12 预选 + 3 心愿）----------------


def test_preconfirm_wishlist_does_not_push_card_over_capacity():
    """预选景点 + 默认勾选的心愿点必须共用同一份容量。

    上海 3 天 = 12 位；先前 12 个候选 + 3 个心愿 = 15，卡面超选。
    """
    names = [
        "外滩",
        "豫园",
        "南京东路步行街",
        "上海博物馆",
        "田子坊",
        "城隍庙",
        "静安寺",
        "东方明珠",
        "陆家嘴",
        "人民广场",
        "上海科技馆",
        "世纪公园",
        "朱家角",
        "七宝古镇",
        "武康路",
    ]
    rows = [
        {
            "name": name,
            "city": "上海",
            "category": "attraction",
            "source": "tripadvisor",
            "tags": ["lp"],
            "_tier": 0,
            "rating": 4.7,
        }
        for name in names
    ]

    class _Store:
        def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
            return [dict(r) for r in rows][:limit]

    class _Items:
        def list_groups(self, *a, **k):
            return {
                "wishlist": [{"name": f"心愿{i}", "city": "上海"} for i in range(1, 4)],
                "scheduled": [],
            }

    agent = PlanningAgent.__new__(PlanningAgent)
    agent._poi_details = _Store()
    agent._trip_items = _Items()
    agent._wish_bindings = {}
    session = PlanSession(session_id="s-sh", device_id="d", cities=["上海"], days=3)

    assert agent.open_site_list_preconfirm(session) is True
    cap = _site_capacity_payload(session)["上海"]
    selected = set(session.pending_sites) | set(session.pending_site_wishes["上海"])
    assert cap == 12
    assert len(selected) == 12
    # 心愿按优先级占位，让位的是尾部候选；让位点仍留在「未纳入」里。
    assert {"心愿1", "心愿2", "心愿3"} <= selected
    displaced = [n for n in names[:12] if n not in selected]
    assert displaced
    assert set(displaced) <= set(session.pending_site_alts["上海"])


def test_capacity_without_plan_uses_city_day_windows():
    """无盘候选卡的容量按每城真实活动天数算，不是总天数除以城市数。"""
    session = PlanSession(
        session_id="s-multi",
        device_id="d",
        cities=["北京", "西安", "上海"],
        days=9,
        city_days={"西安": 3, "上海": 3},
        origin_days=3,
    )
    assert _site_capacity_payload(session) == {"北京": 12, "西安": 12, "上海": 12}


def test_brief_candidates_fit_capacity_and_report_overflow():
    """文字读点：点名 15 处、上海 3 天 → 卡上只默认选 12，其余披露。"""
    agent = PlanningAgent.__new__(PlanningAgent)
    session = PlanSession(session_id="s-brief", device_id="d", cities=["上海"], days=3)
    names = [f"上海景点{i}" for i in range(1, 16)]
    for name in names:
        session.site_cities[name] = "上海"

    kept, overflow = agent._fit_sites_to_capacity(session, names)
    assert kept == names[:12]
    assert overflow == names[12:]
