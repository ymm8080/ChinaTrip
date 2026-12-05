"""同址家族（街区宿主 + 声明场次宴秀）判定——引擎侧唯一口径。

背景（2026-12-05 用户实录 it-daa30ed6db57）：长安十二时辰主题街区与
长安十二时辰·唐宴相距约 0.1km（曼蒂广场同址），引擎却把两者排到不同天。

legacy 组装链早有 `agent.plan._bind_block_family` 收口，但引擎（CP-SAT）
侧 `CandidateItem.same_venue` 一直没有生产者，C-09「同址嵌套」约束形同
死约束。本模块是引擎侧唯一实现，在**求解之前**的两处入口统一打锚：

1. `snapshot_from_request` 装配：给宴秀写 `same_venue` 宿主锚（首屏/重排/
   编辑的会话快照都经此）；
2. `inputs.enrich` 入口：对任何来源的快照（golden/旧语料/其它构造器）
   直接从坐标推导补锚——所有 CP-SAT 约束（C-03 走行、C-05 远端、
   C-09 嵌套）看到同一个锚，不会出现「嵌套要求重叠 + 走行要求不重叠」
   的自相矛盾。

语义与 `itinerary.solver.is_same_venue_food_pair`（≤ SAME_VENUE_KM 的
「一餐一非餐」）一致：只认物理上在一起的同址对；本模块再收窄到
「街区宿主 + 带声明场次的宴秀」，避免把普通午餐硬嵌进博物馆窗。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Iterable, Optional

from app.services.itinerary.models import GeoPoint
from app.services.itinerary.rules import haversine_km
from app.services.trip_orchestrator.nlu import _STREET_DISTRICT_RE

if TYPE_CHECKING:  # pragma: no cover
    from ..types import CandidateItem

#: 同址阈值（km）：与 `itinerary.solver.SAME_VENUE_KM` /
#: legacy `_bind_block_family` 同口径（0.5km）。
SAME_VENUE_KM = 0.5


def is_block_identity(category: object, name: object) -> bool:
    """街区宿主身份：品类 citywalk 或名字带主题街区/街区/步行街语素。"""
    if str(category or "").strip() == "citywalk":
        return True
    return bool(_STREET_DISTRICT_RE.search(str(name or "")))


def is_session_banquet(
    category: object,
    name: object,
    opening_hours: object,
) -> bool:
    """声明场次宴秀：food 卡 + opening_hours 能解析出真实场次。

    与 legacy `_block_family_guest` 同口径——普通餐厅（无「xx:xx场」）不
    算宴秀，不参与街区硬绑，避免把普通午餐嵌进景点窗。
    """
    if str(category or "").strip() != "food":
        return False
    from app.services.itinerary.solver import show_session_starts

    return bool(show_session_starts(str(opening_hours or "")))


def _candidate_xy(cand: "CandidateItem") -> Optional[tuple[float, float]]:
    lon = getattr(cand, "lon", None)
    lat = getattr(cand, "lat", None)
    if lon is None or lat is None:
        return None
    try:
        return (float(lon), float(lat))
    except (TypeError, ValueError):
        return None


def _norm_city(city: object) -> str:
    return str(city or "").strip().removesuffix("市")


def same_venue_host_map(
    candidates: Iterable["CandidateItem"],
) -> dict[str, str]:
    """宴秀 cid → 同址街区宿主 cid（同城 ≤ SAME_VENUE_KM，最近宿主优先）。

    只收「声明场次宴秀 × 街区宿主」；普通餐/普通景点/缺坐标不参与。已有
    显式 `same_venue` 的候选不覆盖（尊重上游/测试的显式锚）。
    """
    cands = list(candidates)
    hosts: list[tuple["CandidateItem", tuple[float, float]]] = []
    for cand in cands:
        if not is_block_identity(
            getattr(cand, "category", None), getattr(cand, "name", None)
        ):
            continue
        xy = _candidate_xy(cand)
        if xy is not None:
            hosts.append((cand, xy))
    if not hosts:
        return {}
    out: dict[str, str] = {}
    for guest in cands:
        cid = str(getattr(guest, "cid", "") or "")
        if not cid or getattr(guest, "same_venue", None):
            continue
        if not is_session_banquet(
            getattr(guest, "category", None),
            getattr(guest, "name", None),
            getattr(guest, "opening_hours", None),
        ):
            continue
        gxy = _candidate_xy(guest)
        if gxy is None:
            continue
        gcity = _norm_city(getattr(guest, "city", None))
        best: Optional[tuple[float, str]] = None
        for host, hxy in hosts:
            if str(getattr(host, "cid", "")) == cid:
                continue
            hcity = _norm_city(getattr(host, "city", None))
            if gcity and hcity and gcity != hcity:
                continue
            km = haversine_km(
                GeoPoint(lon=gxy[0], lat=gxy[1]),
                GeoPoint(lon=hxy[0], lat=hxy[1]),
            )
            if km <= SAME_VENUE_KM and (best is None or km < best[0]):
                best = (km, str(getattr(host, "cid", "")))
        if best is not None:
            out[cid] = best[1]
    return out
