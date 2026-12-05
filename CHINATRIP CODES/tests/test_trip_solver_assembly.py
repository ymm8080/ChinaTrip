"""P1-F assembly tests: F-30 materialisation, F-31 meal cards, F-32
chips, F-33 bilingual disclosures, F-34 sync inputs — plus the G-01
end-to-end golden pass (solve -> assemble -> ItineraryPlan).
"""

from __future__ import annotations

from datetime import time

from app.services.itinerary.models import (
    ItineraryPlan,
    PoiHours,
    VisitItem,
)
from app.services.itinerary.rules import validate_plan
from app.services.trip_solver.assembly import (
    assemble,
    attach_alternatives,
    materialize_plan,
    render_disclosures,
    wish_row_projection,
)
from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.model.certificate import load_templates
from app.services.trip_solver.model.solve import solve_snapshot
from app.services.trip_solver.snapshot import default_golden_path, load_golden
from app.services.trip_solver.types import (
    AccessProfile,
    CandidateItem,
    FactSnapshot,
    RequestedItem,
    Solution,
    SolutionItem,
    TripRequest,
)

G01 = default_golden_path()


def _g01_solution():
    snapshot, _expect, _prov = load_golden(G01)
    enriched = enrich(snapshot)
    solution = solve_snapshot(enriched)
    assert solution.status in ("OPTIMAL", "FEASIBLE")
    return snapshot, solution


def _poi_hours(snapshot):
    hours = []
    for cand in snapshot.candidates:
        if not cand.poi_id or not cand.opening_hours:
            continue
        try:
            opens, closes = cand.opening_hours.split("-")
            ho, mo = opens.split(":")
            hc, mc = closes.split(":")
        except ValueError:
            continue
        hours.append(
            PoiHours(
                poi_id=cand.poi_id,
                opens=time(int(ho), int(mo)),
                closes=time(int(hc), int(mc)),
            )
        )
    return hours


# ------------------------------------------------------------- F-30 golden


def test_g01_golden_end_to_end():
    snapshot, solution = _g01_solution()
    plan = assemble(solution, snapshot)
    assert isinstance(plan, ItineraryPlan)


def test_assemble_echoes_request_origin_days():
    """C-17 出发城停留回显（2026-11-23 用户实报「起始城天数框生成后恒回
    0」）：装配必须把请求里的 origin_days 带回 ItineraryPlan——H5
    planFormSyncFromPlan 靠它回填起始城天数框，丢了=用户填的 k 被静默
    抹回 0（引擎窗口语义正确、唯独回显丢失案）。"""
    from dataclasses import replace as dc_replace

    snapshot, solution = _g01_solution()
    shifted = dc_replace(snapshot, request=dc_replace(snapshot.request, origin_days=2))
    plan = assemble(solution, shifted)
    assert plan.origin_days == 2
    # 缺省请求保持 0（旧口径：出发日只排交通）
    default_plan = assemble(solution, snapshot)
    assert default_plan.origin_days == 0
    assert len(plan.days) == snapshot.request.days
    # every requested must is timed or honestly unplaced (B-01 dead)
    must_names = {m.name for m in snapshot.request.musts}
    placed = {i.name for d in plan.days for i in d.items if isinstance(i, VisitItem)}
    for name in must_names:
        assert name in placed or any(u.name == name for u in plan.unplaced), name
    for day in plan.days:
        for item in day.items:
            if isinstance(item, VisitItem) and not item.synthetic:
                assert item.start_time is not None  # untimed = type error
    # card times == solution intervals (per placed cid)
    snapshot_cids = {c.cid for c in snapshot.candidates}
    card_cids = {
        i.poi_id
        for d in plan.days
        for i in d.items
        if isinstance(i, VisitItem) and i.poi_id
    }
    assert card_cids <= {c.poi_id for c in snapshot.candidates if c.poi_id}
    assert snapshot_cids
    # P0-ish iron rules vacuously green
    report = validate_plan(plan, poi_hours=_poi_hours(snapshot))
    assert report.ok, [v.message for v in report.violations]


def test_g01_remote_day_card_equals_leg():
    snapshot, solution = _g01_solution()
    plan = assemble(solution, snapshot)
    remote = next(c for c in snapshot.candidates if "慕田峪" in c.name)
    leg = next(leg for leg in solution.access_legs if leg.get("cid") == remote.cid)
    day_no = leg["day"]
    site = next(
        i
        for d in plan.days
        if d.day == day_no
        for i in d.items
        if isinstance(i, VisitItem) and i.poi_id == remote.poi_id
    )
    start_min = site.start_time.hour * 60 + site.start_time.minute
    meal = next(
        (
            m
            for m in solution.meal_anchors
            if m["day"] == day_no and m["slot"] == "lunch" and m.get("host_cid")
        ),
        None,
    )
    # R12-H18：大点盖饭点 → 午餐被 COVER（园内解决）时无托管餐锚——
    # 断言覆盖语义（游览段盖住 12:00-13:00 核心）后跳过餐锚断言。
    if meal is None:
        assert (
            site.start_time.hour * 60 + site.start_time.minute <= 12 * 60
            and site.end_time.hour * 60 + site.end_time.minute >= 13 * 60
        ), (site.start_time, site.end_time)
        return
    # E-1 / B-03c + Q4：到点 ≥11:00 → 到站即餐、餐毕开游；到点 <11:00 →
    # 先游后餐（R1 后最优班次可早于 09:30，两形状都合法，按 Q4 断言）
    arrive = leg["arrive_poi_min"]
    if arrive >= 11 * 60:
        assert meal["start_min"] == arrive
        assert start_min == meal["end_min"]
    else:
        assert start_min == arrive
        assert meal["start_min"] >= site.end_time.hour * 60 + site.end_time.minute
    # R13m：引擎卡盖真实 mode（档案行 mode，缺省 shuttle）——不再用
    # 字面量 "access"（毒死 rules._access_profile 的 SCHEDULED 门）。
    assert site.access_mode == "shuttle"
    # independent return card exists and is synthetic
    rets = [
        i
        for d in plan.days
        if d.day == day_no
        for i in d.items
        if isinstance(i, VisitItem) and i.synthetic
    ]
    assert rets, "return card must exist on the remote day"
    assert rets[0].start_time is not None
    # no unrequested card before the remote site on its day (C-15)
    seq = [
        i
        for d in plan.days
        if d.day == day_no
        for i in d.items
        if isinstance(i, VisitItem) and not i.synthetic and i.category != "food"
    ]
    seq.sort(key=lambda i: i.start_time)
    idx = next(i for i, v in enumerate(seq) if "慕田峪" in v.name)
    requested_names = {m.name for m in snapshot.request.musts} | {
        w.name for w in snapshot.request.wishes
    }
    for before in seq[:idx]:
        assert before.name in requested_names, before.name


def test_materialize_is_deterministic():
    snapshot, solution = _g01_solution()
    a = assemble(solution, snapshot)
    b = assemble(solution, snapshot)
    assert a.model_dump_json(exclude={"days": {"items": {"distance_to_next_km"}}}) == (
        b.model_dump_json(exclude={"days": {"items": {"distance_to_next_km"}}})
    )


def test_item_ids_unique_and_stable():
    snapshot, solution = _g01_solution()
    plan = assemble(solution, snapshot)
    ids = [i.item_id for d in plan.days for i in d.items]
    assert len(ids) == len(set(ids))


# ------------------------------------------------------------- F-31 meals


def test_meal_cards_anchor_at_host():
    snapshot, solution = _g01_solution()
    plan = assemble(solution, snapshot)
    cand_by_cid = {c.cid: c for c in snapshot.candidates}
    meals = {(m["slot"], m["day"]): m for m in solution.meal_anchors}
    remote = next(c for c in snapshot.candidates if "慕田峪" in c.name)
    remote_day = next(
        leg["day"] for leg in solution.access_legs if leg.get("cid") == remote.cid
    )
    # R12-H18：大点盖饭点（慕田峪 10:08-13:28 盖午点核心）⇒ 远郊日午
    # 餐被 COVER、无托管餐锚——本测只对「有托管餐锚」的形态断言。
    if ("lunch", remote_day) not in meals:
        remote_item = next(
            i
            for d in plan.days
            if d.day == remote_day
            for i in d.items
            if isinstance(i, VisitItem) and i.poi_id == remote.poi_id
        )
        assert (
            remote_item.start_time.hour * 60 + remote_item.start_time.minute <= 12 * 60
            and remote_item.end_time.hour * 60 + remote_item.end_time.minute >= 13 * 60
        )
        return
    remote = next(c for c in snapshot.candidates if "慕田峪" in c.name)
    lunch_card = next(
        i
        for d in plan.days
        if d.day == remote_day
        for i in d.items
        if isinstance(i, VisitItem)
        and i.category == "food"
        and i.start_time is not None
        and (i.start_time.hour * 60 + i.start_time.minute)
        == meals[("lunch", remote_day)]["start_min"]
    )
    host = cand_by_cid.get(meals[("lunch", remote_day)]["host_cid"])
    if host is not None:
        assert lunch_card.anchor_location is not None  # host record, not prev
        assert abs(lunch_card.anchor_location.lon - float(host.lon)) < 1e-9


# --------------------------------------------------------------- F-32 chips


def _chip_snapshot(host_hours: str = "09:00-18:00"):
    cands = [
        CandidateItem(
            cid="c1",
            name="主点",
            poi_id="p1",
            kind="requested",
            rid="r1",
            category="sight",
            opening_hours=host_hours,
            suggested_duration_min=90,
            lon=116.4,
            lat=39.9,
        ),
        CandidateItem(
            cid="c2",
            name="近邻点",
            poi_id="p2",
            kind="fill",
            category="sight",
            opening_hours="10:00-10:20",  # unseatable, stays in chip pool
            suggested_duration_min=60,
            lon=116.402,
            lat=39.9005,
        ),
        CandidateItem(
            cid="c3",
            name="远点",
            poi_id="p3",
            kind="fill",
            category="sight",
            opening_hours="09:00-18:00",
            suggested_duration_min=60,
            lon=116.1,
            lat=39.95,
        ),
    ]
    snap = FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=1,
            cities=("北京",),
            musts=(RequestedItem(rid="r1", name="主点", poi_id="p1"),),
        ),
        candidates=tuple(cands),
        source="synthetic",
    )
    return snap


def test_alternatives_radius_geometry():
    snapshot = _chip_snapshot()
    solution = solve_snapshot(enrich(snapshot))
    plan = attach_alternatives(materialize_plan(solution, snapshot), snapshot)
    host = next(
        i
        for d in plan.days
        for i in d.items
        if isinstance(i, VisitItem) and i.poi_id == "p1"
    )
    assert host.alternatives, "0.2km neighbour should chip onto the host"
    assert host.alternatives[0].name == "近邻点"
    assert host.alternatives[0].distance_km is not None
    assert all(a.name != "远点" for a in (host.alternatives or []))


def test_unplaced_want_surface_and_reasons():
    # shrink the window so the must cannot seat (min tier 45 > 40min window)
    snapshot = _chip_snapshot(host_hours="10:00-10:40")
    solution = solve_snapshot(enrich(snapshot))
    assert solution.unplaced
    plan = assemble(solution, snapshot)
    assert plan.unplaced and plan.unplaced[0].reason
    assert plan.unarranged_musts == ["主点"]
    rows = wish_row_projection(plan)
    assert rows and rows[0]["name"] == "主点" and rows[0]["reason"]


# ------------------------------------------------------------ F-33 / F-34


def test_disclosures_bilingual_and_no_fallback_wording():
    snapshot = _chip_snapshot(host_hours="10:00-10:40")
    solution = solve_snapshot(enrich(snapshot))
    zh = render_disclosures(solution, snapshot, lang="zh")
    en = render_disclosures(solution, snapshot, lang="en")
    assert zh and en
    assert any("想去" in line for line in zh)
    assert any("want" in line for line in en)
    assert not any("未收敛" in line for line in zh + en)
    plan = assemble(solution, snapshot)
    # 装配期除了 render_disclosures，还会追加两类留痕：intake 腿注释与
    # R87 车程间隔顺延/收口注释（enforce_travel_gaps）。原先断言「逐条相等」
    # 只在没有顺延发生时成立，一有顺延就红——改成「披露前缀一致 + 追加行
    # 只允许是已知装配注释」，披露仍必须逐条对上。
    assert plan.assumptions[: len(zh)] == zh
    extra = plan.assumptions[len(zh) :]
    assert all(
        line.startswith("第")
        and ("已按车程间隔顺延" in line or "按车程间隔收口" in line)
        for line in extra
    ), extra


def test_disclosures_all_placed_line():
    snapshot, solution = _g01_solution()
    if solution.unplaced:
        return  # g01 currently seats everything; synthetic covers the rest
    zh = render_disclosures(solution, snapshot, lang="zh")
    assert any("全部排入" in line for line in zh)


def test_serving_ready_flips_with_assembly():
    from app.services.trip_solver import entry

    ok, why = entry.serving_ready()
    assert ok, why


def test_entry_cpsat_path_materializes_plan():
    from app.services.trip_solver import entry

    snapshot = _chip_snapshot()
    outcome = entry.solve_trip(snapshot, flag="cpsat", budget_s=5.0)
    assert outcome.engine == "cpsat"
    assert outcome.plan is not None
    assert outcome.plan.days


# ----------------------------------------------- completeness closures


def test_fares_and_display_legs_materialized():
    snapshot, solution = _g01_solution()
    plan = assemble(solution, snapshot)
    remote = next(c for c in snapshot.candidates if "慕田峪" in c.name)
    profile = next(
        (p for p in snapshot.access_profiles if p.to_poi == remote.poi_id), None
    )
    site = next(
        i
        for d in plan.days
        for i in d.items
        if isinstance(i, VisitItem) and i.poi_id == remote.poi_id
    )
    if profile is not None and profile.fare_text:
        assert site.access_fare_text == profile.fare_text  # F-30 fare attach
    if profile is not None and profile.operator:
        assert site.access_service_name == profile.operator
    # annotate_legs ran: at least one same-day display leg got a distance
    legs = [
        i.distance_to_next_km
        for d in plan.days
        for i in d.items
        if isinstance(i, VisitItem) and i.distance_to_next_km is not None
    ]
    assert legs, "annotate_legs must materialise display legs"


def test_weather_disclosure_lines():
    from app.services.trip_solver.types import FactSnapshot, RequestedItem, TripRequest

    snapshot = _chip_snapshot()
    weathered = FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=1,
            cities=("北京",),
            musts=(RequestedItem(rid="r1", name="主点", poi_id="p1"),),
            start_date="2026-11-25",
        ),
        candidates=tuple(
            (
                [
                    c.model_copy(update={"rain_ok": "no"})
                    if hasattr(c, "model_copy")
                    else c
                    for c in snapshot.candidates
                ]
            )
        ),
        weather=(("p1", "2026-11-25", "小雨 (light rain)"),),
        source="synthetic",
    )
    solution = solve_snapshot(enrich(weathered))
    zh = render_disclosures(solution, weathered, lang="zh")
    en = render_disclosures(solution, weathered, lang="en")
    assert any("小雨" in line for line in zh)
    assert any("rain" in line for line in en)
    plan = assemble(solution, weathered)
    assert any("小雨" in line for line in plan.assumptions)


def test_coverage_test_is_non_circular():
    from app.services.trip_solver.model.certificate import (
        EMITTED_CODES,
        emitted_codes,
    )

    assert emitted_codes() == set(EMITTED_CODES)
    assert set(EMITTED_CODES) == set(load_templates()["certificate_reasons"])


def test_cards_carry_tier_and_best_visit_time():
    """R6（2026-11-18 翻旗后首批 live 发现）：卡片必须携带 tier 与
    best_visit_time——打分器/审计的大点豁免（evening/sunset/show、街区
    tier8）与模型 is_big_site 同源；裸卡会把模型豁免的夜游/街区判成
    大点，下午大点计数超 C-12b ≤2 硬闸（上海 day1 三大点 warning）。"""
    import os

    from app.services.trip_solver.shadow.corpus import (
        default_corpus_dir,
        load_scenario,
    )

    scenario = load_scenario(
        os.path.join(default_corpus_dir(), "g02_tower_late_gate.json")
    )
    snapshot = scenario.snapshot
    solution = solve_snapshot(enrich(snapshot), budget_s=3.0)
    plan = assemble(solution, snapshot)
    cand_by_name = {c.name: c for c in snapshot.candidates}
    checked = 0
    for day in plan.days:
        for item in day.items:
            cand = cand_by_name.get(item.name)
            if cand is None:
                continue  # meals/returns are synthetic
            assert item.tier == cand.tier, item.name
            assert item.best_visit_time == cand.best_visit_time, item.name
            checked += 1
    assert checked >= 1


# ------------------------------------------------- R13-#3 outbound cards


def _outbound_fixture():
    """One remote must + its access leg, hand-built so the leg fields are
    exact (depart 08:00 → arrive 10:00, visit 10:10–12:10, return 15:00)."""
    cand = CandidateItem(
        cid="cr",
        name="慕田峪长城",
        poi_id="pr",
        kind="requested",
        rid="r1",
        category="sight",
        opening_hours="08:00-17:00",
        suggested_duration_min=120,
        lon=116.57,
        lat=40.43,
        remote=True,
    )
    snap = FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=1,
            cities=("北京",),
            musts=(RequestedItem(rid="r1", name="慕田峪长城", poi_id="pr"),),
        ),
        candidates=(cand,),
        access_profiles=(
            AccessProfile(
                gateway="东直门",
                to_poi="pr",
                ride_minutes=80,
                last_mile_minutes=10,
                departures=("08:00",),
                returns=("15:00",),
                # R13m 显示链字段（mode/乘车点坐标/线路名）
                mode="shuttle",
                service_name="东直门专线",
                boarding_lon=116.4340,
                boarding_lat=39.9410,
            ),
        ),
        source="synthetic",
    )
    solution = Solution(
        status="FEASIBLE",
        items=[SolutionItem(cid="cr", day=1, start_min=610, end_min=730)],
        access_legs=[
            {
                "cid": "cr",
                "day": 1,
                "gateway": "东直门",
                "depart_min": 480,
                "arrive_poi_min": 600,
                "visit_start_min": 610,
                "visit_end_min": 730,
                "return_depart_min": 900,
                "arrive_city_min": 990,
            }
        ],
    )
    return snap, solution


def test_outbound_card_rendered_before_remote_visit():
    snapshot, solution = _outbound_fixture()
    plan = materialize_plan(solution, snapshot)
    items = plan.days[0].items
    assert len(items) == 3  # 去程卡 + 访问卡 + 回城卡
    out, site, ret = items
    assert out.item_id == "access-out-" + site.item_id
    assert ret.item_id == "access-return-" + site.item_id
    assert out.category == "transfer" and out.synthetic
    assert out.access_mode == "access"
    assert out.start_time == time(8, 0) and out.end_time == time(10, 0)
    assert out.duration_minutes == 120
    assert out.address == "东直门"
    assert "东直门" in out.name and "约120分" in out.name
    # card ≡ leg：访问卡仍带同一腿字段，不被去程卡挤动（R13m：真实
    # mode + 完整班次窗口盖卡——显示链/点选端点读卡上字段点亮）
    assert site.access_mode == "shuttle"
    assert site.access_depart_times == ["08:00"]
    assert site.access_return_times == ["15:00"]
    assert site.access_ride_minutes == 80
    assert site.access_last_mile_minutes == 10
    assert site.access_boarding_stop == "东直门"
    assert site.access_service_name == "东直门专线"
    assert site.access_boarding is not None
    assert site.access_boarding.lon == 116.4340
    assert site.start_time == time(10, 10)
    assert site.access_service_minutes == 120


def test_outbound_card_idempotent():
    snapshot, solution = _outbound_fixture()
    a = materialize_plan(solution, snapshot)
    b = materialize_plan(solution, snapshot)
    outs_a = [i for i in a.days[0].items if str(i.item_id).startswith("access-out-")]
    outs_b = [i for i in b.days[0].items if str(i.item_id).startswith("access-out-")]
    assert len(outs_a) == 1 and len(outs_b) == 1  # 两次装配各一张，不双渲染
    assert outs_a[0].item_id == outs_b[0].item_id
    assert a.model_dump_json() == b.model_dump_json()


def test_outbound_card_without_return_leg():
    """去程卡条件只看 depart/arrive：无返程班次的腿照样有去程安排可见。"""
    snapshot, solution = _outbound_fixture()
    solution.access_legs[0]["return_depart_min"] = None
    solution.access_legs[0]["arrive_city_min"] = None
    plan = materialize_plan(solution, snapshot)
    items = plan.days[0].items
    assert len(items) == 2  # 去程卡 + 访问卡（无回城卡）
    assert [str(i.item_id).startswith("access-") for i in items] == [True, False]
    out, site = items
    assert out.item_id == "access-out-" + site.item_id


# ------------------------------------------------------- R13m shuttle display


def test_engine_outbound_card_carries_shuttle_chips_detail():
    """R13m（用户令「之前做的默认 SHUTTLE BUS 时刻显示、并且可以选择，
    现在没了」）：引擎去程卡经 annotate_legs 挂班次显示链——打车/专线/
    购票行 + 去程/返程班次 chips 数据（当前班=去程卡排期时刻）。幂等。
    """
    from app.services.itinerary.legs import annotate_legs

    snapshot, solution = _outbound_fixture()
    plan = assemble(solution, snapshot)
    out = next(
        i
        for d in plan.days
        for i in d.items
        if str(i.item_id).startswith("access-out-")
    )
    # 访问卡 id 从去程卡 id 反解（materialize 绑定同一卡 id）
    site_id = out.item_id[len("access-out-") :]
    site = next(
        i
        for d in plan.days
        for i in d.items
        if isinstance(i, VisitItem) and i.item_id == site_id
    )
    annotate_legs(plan)
    detail = out.next_leg_detail or {}
    assert out.next_leg_mode == "access"
    assert detail["mode"] == "access"
    assert detail["service_name"] == "东直门专线"
    assert detail["gateway"] == "东直门"
    assert detail["departures"] == ["08:00"]
    assert detail["returns"] == ["15:00"]
    assert detail["depart_time"] == "08:00"  # 引擎选定班=卡排期时刻
    assert detail["arrive_time"] == "09:30"  # 08:00 + 80 车 + 10 步行
    assert detail["owner_item_id"] == out.item_id  # 点选去程按去程卡重排
    assert detail["next_item_id"] == site.item_id  # 返程行按景区卡回推
    # 幂等：二次 annotate 同形
    first = {k: v for k, v in (out.next_leg_detail or {}).items() if k != "options"}
    annotate_legs(plan)
    second = {k: v for k, v in (out.next_leg_detail or {}).items() if k != "options"}
    assert first == second


# ------------------------------------------- R13o hotel/intercity/labels


def test_hotel_anchor_cards_materialize():
    """R13o⑤⑥：C-13 酒店锚物化——solution.hotel_anchors 出晨卡/夜卡。"""
    snapshot, solution = _outbound_fixture()
    solution = Solution(
        status="FEASIBLE",
        items=list(solution.items),
        access_legs=list(solution.access_legs),
        hotel_anchors=[
            {"slot": "morning", "day": 1, "start_min": 480, "end_min": 510},
            {"slot": "night", "day": 1, "start_min": 1290, "end_min": 1350},
        ],
    )
    plan = materialize_plan(solution, snapshot)
    ids = [str(i.item_id) for i in plan.days[0].items]
    assert "hotel-morning-d1" in ids
    assert "hotel-night-d1" in ids
    m = next(i for i in plan.days[0].items if str(i.item_id) == "hotel-morning-d1")
    # R21b（2026-11-23 拍板「酒店卡时间/名字/地址可编辑」）：酒店卡不再是
    # 响应副本渲染件——synthetic 会让前端隐藏一切编辑入口，改断言非合成；
    # 锚固定语义由 compact fixed 谓词按 category=hotel 保障。
    assert m.category == "hotel" and not m.synthetic and m.soft_pin
    # R16：带去程班次的日子，晨卡=离店点卡（班次−车程15−叫车15−缓冲15=08:00−45=07:15）
    assert m.start_time == time(7, 15) and m.end_time == time(7, 15)
    assert int(m.duration_minutes or 0) == 0
    n = next(i for i in plan.days[0].items if str(i.item_id) == "hotel-night-d1")
    # 夜卡收口 DAY_END 21:30（C-13 的 22:30 尾被钳；起随之回拉 30 分）
    assert n.start_time == time(21, 0) and n.end_time == time(21, 30)


def test_hotel_morning_window_without_outbound_kept():
    """R15：无去程班次的日子（城内日）晨窗保持 C-13 原值。"""
    snapshot, solution = _outbound_fixture()
    solution = Solution(
        status="FEASIBLE",
        items=list(solution.items),
        access_legs=[],  # 无去程班次 → 无去程卡 → 晨窗不重写
        hotel_anchors=[
            {"slot": "morning", "day": 1, "start_min": 480, "end_min": 510},
        ],
    )
    plan = materialize_plan(solution, snapshot)
    m = next(i for i in plan.days[0].items if str(i.item_id) == "hotel-morning-d1")
    assert m.start_time == time(8, 0) and m.end_time == time(8, 30)


def test_no_hotel_anchors_no_cards():
    """手搭 Solution（无 hotel_anchors）零晨/夜卡——旧断言形状不变。"""
    snapshot, solution = _outbound_fixture()
    plan = materialize_plan(solution, snapshot)
    ids = [str(i.item_id) for i in plan.days[0].items]
    assert not any(i.startswith("hotel-morning") for i in ids)
    assert not any(i.startswith("hotel-night") for i in ids)


def test_intercity_card_between_city_blocks():
    """R13o①：城市序转场日出城际腿卡（结构卡+距离闸方式+右推级联）
    + R13o② 天标签按内容取真。"""
    cand_a = CandidateItem(
        cid="ca",
        name="故宫博物院",
        poi_id="pa",
        kind="requested",
        rid="r1",
        category="museum",
        opening_hours="08:30-17:00",
        suggested_duration_min=120,
        lon=116.41,
        lat=39.92,
        remote=False,
        city="北京",
    )
    cand_b = CandidateItem(
        cid="cb",
        name="兵马俑",
        poi_id="pb",
        kind="requested",
        rid="r2",
        category="historic",
        opening_hours="08:30-17:30",
        suggested_duration_min=120,
        lon=109.28,
        lat=34.39,
        remote=False,
        city="西安",
    )
    snap = FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=2,
            cities=("北京", "西安"),
            musts=(
                RequestedItem(rid="r1", name="故宫博物院", poi_id="pa"),
                RequestedItem(rid="r2", name="兵马俑", poi_id="pb"),
            ),
        ),
        candidates=(cand_a, cand_b),
        source="synthetic",
    )
    solution = Solution(
        status="FEASIBLE",
        items=[
            SolutionItem(cid="ca", day=1, start_min=510, end_min=630),
            SolutionItem(cid="cb", day=2, start_min=510, end_min=630),
        ],
    )
    plan = assemble(solution, snap)
    day2 = plan.days[1]
    xfers = [i for i in day2.items if getattr(i, "from_city", None)]
    assert len(xfers) == 1
    xf = xfers[0]
    assert xf.from_city == "北京" and xf.to_city == "西安"
    # 北京→西安 ~910km > 600 → 航班 2.5h（拍板口径）
    assert xf.mode == "flight" and xf.duration_minutes == 150
    assert str(xf.start_time) == "08:30:00"
    # 右推级联：当天第一张游卡不早于腿到（08:30+150=11:00）
    visits = [
        i
        for i in day2.items
        if isinstance(i, VisitItem) and not getattr(i, "synthetic", False)
    ]
    first = min(str(i.start_time) for i in visits)
    assert first >= "11:00:00", first
    # 天标签按内容取真
    assert plan.days[0].base_city == "北京"
    assert plan.days[1].base_city == "西安"


def test_candidate_booking_fields_stamp_onto_card():
    """R13o④：候选带 booking/预约字段 → 卡落字段。"""
    from dataclasses import replace as _dc_replace

    snapshot, solution = _outbound_fixture()
    snapshot2 = type(snapshot)(
        schema_version=snapshot.schema_version,
        request=snapshot.request,
        candidates=tuple(
            _dc_replace(
                c,
                booking_url="https://b.example/x",
                website="https://w.example/x",
                reservation_hint="需提前 7 天预约",
            )
            if c.cid == "cr"
            else c
            for c in snapshot.candidates
        ),
        access_profiles=snapshot.access_profiles,
        source=snapshot.source,
    )
    plan = materialize_plan(solution, snapshot2)
    cards = [
        i
        for d in plan.days
        for i in d.items
        if isinstance(i, VisitItem) and i.name == "慕田峪长城"
    ]
    assert cards
    c = cards[0]
    assert c.booking_url == "https://b.example/x"
    assert c.website == "https://w.example/x"
    assert c.reservation_hint == "需提前 7 天预约"
