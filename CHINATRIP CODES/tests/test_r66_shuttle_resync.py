# -*- coding: utf-8 -*-
"""R66 班次表重对齐读闸（2026-11-30 用户实录 Day8 四时刻矛盾）：

用户实盘：晨卡 07:45 出发、打车行 08:15、去程卡面 09:00-10:38、明细/班次
chips 按时刻表报「发车 09:30、到站 11:08」，景点 10:38 开游比班车到站早
半小时——编辑游标把引擎去程卡挪离了班次表网格，全链没有一道闸把它拉回
真实班次。

用例：
- 漂移吸附：卡 09:00 → 读闸吸附 09:30、卡面 [09:30,11:08]、景点 11:08
  开游、晨卡随班次平移；幂等（第二遍零披露零变化）。
- 权威面：chosen_depart 把漂移卡钳回用户点选班次（铁律 19）；网格上的
  卡零变化；钉住卡不碰；无班次表不碰。
- GET 接线：读路径跑闸，响应卡面与明细同口径（发车=卡面 start）。
判据全是类级语义（班次表网格成员资格），不嗅探卡名文案。
"""

from datetime import time as dtime

from fastapi.testclient import TestClient

from app.api.plan import (
    _resync_engine_shuttle_timetable,
    _save_session,
    get_plan_sessions,
)
from app.services.itinerary import VisitItem
from tests.test_plan_api import (
    DEVICE_HEADERS,
    _engine_departure_session_app,
    _engine_mutianyu_store,
)


def _drift_like_live(session):
    """复刻线上 Day8 漂移形状：卡 09:00（班次表无此班）98 分收 10:38、
    景点 10:38 开游；晨卡 07:45 单点。"""
    day = session.plan.days[0]
    items = {i.item_id: i for i in day.items}
    out, mt = items["access-out-mt"], items["mt"]
    out.start_time = dtime(9, 0)
    out.end_time = dtime(10, 38)
    mt.start_time = dtime(10, 38)
    morning = VisitItem(
        item_id="hotel-morning-d1",
        name="🏨 从酒店出发",
        category="hotel",
        city="北京",
        day=1,
        start_time=dtime(7, 45),
        end_time=dtime(7, 45),
        duration_minutes=0,
        soft_pin=True,
    )
    day.items.insert(0, morning)
    return out, mt, morning


def _unit_session():
    app = _engine_departure_session_app()
    store = app.dependency_overrides[get_plan_sessions]()
    session = store.get("s-depe", device_id="device-1")
    return app, session


def _times(item):
    st = item.start_time
    en = item.end_time
    return (
        (st.hour, st.minute) if st else None,
        (en.hour, en.minute) if en else None,
    )


def test_resync_snaps_drifted_card_and_day_agrees():
    access_services = _engine_mutianyu_store()
    try:
        _app, session = _unit_session()
        _out, _mt, _morning = _drift_like_live(session)
        notes = _resync_engine_shuttle_timetable(session)
        assert notes, "漂移卡必须触发披露"
        items = {i.item_id: i for i in session.plan.days[0].items}
        out2 = items["access-out-mt"]
        mt2 = items["mt"]
        # 卡面吸附到真实班次，跨度=车程+落客步行（90+8=98）
        assert _times(out2) == ((9, 30), (11, 8))
        # 景点=班车到站开游（四时刻矛盾的裁决断言）
        assert _times(mt2)[0] == (11, 8)
        # 晨卡随班次平移且不与去程卡重叠
        m2 = items["hotel-morning-d1"]
        assert _times(m2)[0] == (8, 15)
        assert m2.end_time is not None and m2.end_time <= out2.start_time
        # 幂等：第二遍零披露零变化
        before = {i.item_id: _times(i) for i in session.plan.days[0].items}
        notes2 = _resync_engine_shuttle_timetable(session)
        assert notes2 == []
        after = {i.item_id: _times(i) for i in session.plan.days[0].items}
        assert before == after
    finally:
        access_services.configure_store(None)


def test_save_session_persists_real_930_98min_arrival():
    """it-d5ce80e6bc4d Day1 落库口：09:30 车 + 90 车上 + 8 落客=11:08，
    不能把慕田峪开游/到站钉在 10:38。"""
    access_services = _engine_mutianyu_store()
    try:
        _app, session = _unit_session()
        session.plan.itinerary_id = "it-d5ce80e6bc4d"
        _out, _mt, _morning = _drift_like_live(session)
        _out.start_time = dtime(9, 0)
        _out.end_time = dtime(10, 38)
        _mt.start_time = dtime(10, 38)

        class _Store:
            saved = None

            def save(self, value):
                self.saved = value

        store = _Store()
        _save_session(object(), store, session)

        items = {i.item_id: i for i in session.plan.days[0].items}
        assert _times(items["access-out-mt"]) == ((9, 30), (11, 8))
        assert _times(items["mt"])[0] == (11, 8)
        assert store.saved is session
    finally:
        access_services.configure_store(None)


def test_resync_honours_chosen_depart():
    _app, session = _unit_session()
    out, mt, _morning = _drift_like_live(session)
    out.start_time = dtime(9, 20)
    out.end_time = dtime(10, 58)
    mt.start_time = dtime(10, 58)
    mt.access_chosen_depart = "08:30"
    notes = _resync_engine_shuttle_timetable(session)
    assert notes
    day = session.plan.days[0]
    out2 = next(i for i in day.items if i.item_id == "access-out-mt")
    mt2 = next(i for i in day.items if i.item_id == "mt")
    assert _times(out2)[0] == (8, 30)
    # 景点=班车到站开游（点选权威也保持链一致性）
    assert _times(mt2)[0] == (10, 8)


def test_resync_noop_when_on_grid():
    _app, session = _unit_session()
    day = session.plan.days[0]
    before = {i.item_id: _times(i) for i in day.items}
    notes = _resync_engine_shuttle_timetable(session)
    assert notes == []  # 08:30 本来就在班次表网格上
    after = {i.item_id: _times(i) for i in day.items}
    assert before == after


def test_resync_skips_pinned_site():
    _app, session = _unit_session()
    out, mt, _morning = _drift_like_live(session)
    mt.pinned = True
    notes = _resync_engine_shuttle_timetable(session)
    assert notes == []
    assert _times(out)[0] == (9, 0)


def test_resync_skips_without_timetable():
    _app, session = _unit_session()
    out, mt, _morning = _drift_like_live(session)
    mt.access_depart_times = None
    mt.next_leg_detail = {"mode": "access"}
    notes = _resync_engine_shuttle_timetable(session)
    assert notes == []
    assert _times(out)[0] == (9, 0)


def test_resync_pulls_site_back_to_arrival():
    """线上 Day8 后续形态：卡漂离网格且景点开游晚于到站——吸附班次后
    景点钳到「到站即开游」，尾段同量平移；两步各自幂等。"""
    _app, session = _unit_session()
    out, mt, _morning = _drift_like_live(session)
    mt.start_time = dtime(12, 8)
    mt.end_time = dtime(16, 8)
    notes = _resync_engine_shuttle_timetable(session)
    assert notes
    items = {i.item_id: i for i in session.plan.days[0].items}
    assert _times(items["access-out-mt"]) == ((9, 30), (11, 8))
    assert _times(items["mt"]) == ((11, 8), (15, 8))
    assert _resync_engine_shuttle_timetable(session) == []


def test_resync_fixes_site_drift_alone():
    """卡已在网格上、只有景点开游漂离到站：照样钳回（同一类语义）。"""
    _app, session = _unit_session()
    out, mt, _morning = _drift_like_live(session)
    out.start_time = dtime(9, 30)
    out.end_time = dtime(11, 8)
    mt.start_time = dtime(12, 8)
    mt.end_time = dtime(16, 8)
    notes = _resync_engine_shuttle_timetable(session)
    assert notes
    items = {i.item_id: i for i in session.plan.days[0].items}
    assert _times(items["access-out-mt"]) == ((9, 30), (11, 8))
    assert _times(items["mt"]) == ((11, 8), (15, 8))
    assert _resync_engine_shuttle_timetable(session) == []


def test_resync_yields_to_same_venue_meal_between():
    """卡在网格上、景点开游晚于到站，但 [到站,开游] 之间被同址午餐占住
    ——餐锚系统的有意落位（F-22 到站→同址餐→开游）：让位不拉、零披露。"""
    _app, session = _unit_session()
    out, mt, _morning = _drift_like_live(session)
    out.start_time = dtime(9, 30)
    out.end_time = dtime(11, 8)
    mt.start_time = dtime(12, 38)
    mt.end_time = dtime(16, 38)
    lunch = next(i for i in session.plan.days[0].items if i.item_id == "meal-lunch-1")
    lunch.start_time = dtime(11, 30)
    lunch.end_time = dtime(12, 30)
    notes = _resync_engine_shuttle_timetable(session)
    assert notes == []  # 无实改不记披露，也不与餐锚系统打架
    items = {i.item_id: i for i in session.plan.days[0].items}
    assert _times(items["mt"]) == ((12, 38), (16, 38))
    assert _resync_engine_shuttle_timetable(session) == []


def test_get_path_resyncs_drifted_outbound_card(monkeypatch):
    import app.services.agent.plan as agent_plan_mod

    monkeypatch.setattr(
        agent_plan_mod, "_apply_flag_schedule", lambda plan: None, raising=True
    )
    access_services = _engine_mutianyu_store()
    try:
        app = _engine_departure_session_app()
        store = app.dependency_overrides[get_plan_sessions]()
        session = store.get("s-depe", device_id="device-1")
        _drift_like_live(session)
        store.save(session)
        with TestClient(app) as client:
            r = client.get("/api/v1/plan/s-depe", headers=DEVICE_HEADERS)
            assert r.status_code == 200, r.text
            items = {i["item_id"]: i for i in r.json()["plan"]["days"][0]["items"]}
            out = items["access-out-mt"]
            assert out["start_time"].startswith("09:30")
            assert out["end_time"].startswith("11:08")
            assert items["mt"]["start_time"] >= "11:08"
            # 明细与卡面同口径：发车=卡面 start（9:00 幻影班次不再出现）
            leg = out.get("next_leg_detail") or {}
            assert leg.get("depart_time") == "09:30"
            assert leg.get("board_time") == "09:30"
    finally:
        access_services.configure_store(None)
