# -*- coding: utf-8 -*-
"""R91 (2026-12-05): daytime gate must stop non-evening must-visits.

User report on ``it-fc76fdeb4b1c``: 景山公园 (best_visit_time=any) was left
at 19:00 under the old "must-visits outrank the daytime entry band" note.
The daytime gate now strips such a slot and the rescue channel reseats the
must inside a legal daytime window. Night-attribute musts are untouched.
"""

from datetime import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.plan import get_plan_sessions, get_planning_agent, router
from app.services.agent.plan import (
    PlanningAgent,
    PlanSession,
    PlanSessionStore,
    _evict_evening_gate_breachers,
    enforce_entry_gate,
)
from app.services.itinerary.hotfix_1117 import rescue_entry_gated_musts
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem


def _site(name, start, end, *, item_id, must=True, bvt="any", hours="06:30-20:00"):
    return VisitItem(
        item_id=item_id,
        name=name,
        poi_id="poi-r91-%s" % item_id,
        category="park",
        city="北京",
        day=1,
        start_time=start,
        end_time=end,
        must=must,
        best_visit_time=bvt,
        duration_minutes=120,
        opening_hours=hours,
        location=GeoPoint(lon=116.396, lat=39.906),
    )


def _plan(*items):
    return ItineraryPlan(
        itinerary_id="it-r91",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=list(items))],
    )


def test_jingshan_1900_is_stopped_by_outbound_gate_and_reseated():
    jingshan = _site("景山公园", time(19, 0), time(21, 0), item_id="v9")
    filler = _site("补点", time(13, 0), time(15, 0), item_id="f9", must=False)
    plan = _plan(filler, jingshan)

    notes = enforce_entry_gate(plan)
    assert jingshan.start_time is None and jingshan.end_time is None
    assert notes and "景山公园" in notes[0] and "白天入场闸" in notes[0]
    assert not any("保留晚间时刻" in n for n in notes)

    rescue = rescue_entry_gated_musts(plan, must_names=["景山公园"], lang="zh")
    assert rescue and jingshan.start_time is not None
    assert jingshan.start_time <= time(16, 30)
    assert not plan.unplaced


def test_link_confirmed_must_rescued_even_when_not_in_must_names():
    # In it-fc76fdeb4b1c the link-confirmed sites (景山 included) carry
    # must=True on the card but are absent from session.must_visits. The
    # rescue channel must still see them, otherwise the gate would drop them
    # to unplaced instead of reseating them in a daytime slot.
    jingshan = _site("景山公园", time(19, 0), time(21, 0), item_id="v9")
    filler = _site("补点", time(13, 0), time(15, 0), item_id="f9", must=False)
    plan = _plan(filler, jingshan)

    enforce_entry_gate(plan)
    rescue = rescue_entry_gated_musts(plan, must_names=[], lang="zh")
    assert rescue and jingshan.start_time is not None
    assert jingshan.start_time <= time(16, 30)
    assert not plan.unplaced


def test_jingshan_1900_is_stopped_by_eviction_gate_without_dropping_card():
    jingshan = _site("景山公园", time(19, 0), time(21, 0), item_id="v9")
    plan = _plan(jingshan)

    notes = _evict_evening_gate_breachers(plan)
    assert plan.days[0].items == [jingshan]
    assert jingshan.start_time is None
    assert not plan.unplaced
    assert notes and "白天入场闸" in notes[0]
    assert not any("保留晚间时刻" in n for n in notes)


def test_evening_must_still_keeps_its_night_slot():
    cruise = _site(
        "夜游",
        time(19, 30),
        time(21, 0),
        item_id="v10",
        bvt="evening",
        hours="18:00-22:00",
    )
    plan = _plan(cruise)
    assert enforce_entry_gate(plan) == []
    assert cruise.start_time == time(19, 30)
    assert _evict_evening_gate_breachers(plan) == []
    assert cruise.start_time == time(19, 30)


def test_get_plan_response_never_delivers_jingshan_at_1900():
    # Real GET route, not just the unit seam: the persisted session holds the
    # reported card; the delivered plan must not carry a 19:00 景山.
    class _NoLLM:
        name = "stub"

        async def chat(self, messages, *, temperature=0.3, max_tokens=None):
            raise AssertionError("read gate must not call the LLM")

    agent = PlanningAgent(_NoLLM())

    async def _noop_refresh_legs(session, **_kw):
        return None

    agent.refresh_legs = _noop_refresh_legs
    app = FastAPI()
    store = PlanSessionStore()
    app.dependency_overrides[get_planning_agent] = lambda: agent
    app.dependency_overrides[get_plan_sessions] = lambda: store
    app.include_router(router)
    session = PlanSession(
        session_id="s-r91",
        device_id="dev-r91",
        state="ready",
        must_visits=[],
    )
    session.plan = _plan(_site("景山公园", time(19, 0), time(21, 0), item_id="v9"))
    store.save(session)

    resp = TestClient(app).get("/api/v1/plan/s-r91", headers={"X-Device-ID": "dev-r91"})
    assert resp.status_code == 200
    body = resp.json()
    cards = {
        item["name"]: item
        for day in body["plan"]["days"]
        for item in day["items"]
    }
    assert cards.get("景山公园", {}).get("start_time") != "19:00:00"
    assumptions = body["plan"].get("assumptions") or []
    assert any("景山公园" in a and "白天入场闸" in a for a in assumptions)
    assert not any("保留晚间时刻" in a for a in assumptions)
