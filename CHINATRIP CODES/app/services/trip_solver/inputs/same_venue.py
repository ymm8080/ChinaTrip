"""同址家族（街区宴秀 / 景区演出）判定——引擎侧唯一口径。

两个用户实录（2026-12-05）：
- it-daa30ed6db57：长安十二时辰主题街区 ↔ 唐宴 ≈0.1km，拆到两天；
- it-35388ff7afd7：秦始皇帝陵博物院（兵马俑）↔《秦俑情》≈0.65km，拆到
  D5/D6——演出和它所在景区被天气层/日容量拉散。

legacy 组装链早有 `agent.plan._bind_block_family` 收口，但引擎（CP-SAT）
侧 `CandidateItem.same_venue` 一直没有生产者，C-09「同址嵌套」约束形同
死约束。本模块是引擎侧唯一实现，在**求解之前**的两处入口统一打锚：

1. `snapshot_from_request` 装配：给体验写 `same_venue` 宿主锚（首屏/重排/
   编辑的会话快照都经此）；
2. `inputs.enrich` 入口：对任何来源的快照（golden/旧语料/其它构造器）
   直接从坐标推导补锚——所有 CP-SAT 约束（C-03 走行、C-05 远端、
   C-09 同日）看到同一个锚，不会出现「嵌套要求重叠 + 走行要求不重叠」
   的自相矛盾。

两类同址体验：
- 街区宿主 + 声明场次宴秀：≤ SAME_VENUE_KM（0.5km），同日 + 嵌套窗；
- 景区宿主 + 演出/场馆（entertainment / bv=show）：≤ SHOW_VENUE_KM
  （2.0km），只同日不嵌套（演出有自己场次窗，硬嵌反而不可行）。
普通餐/普通景点不参与，避免把午餐硬嵌进博物馆窗。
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
#: 演出/场馆同址阈值（km，2026-12-05 用户实录 it-35388ff7afd7：《秦俑情》
#: 与兵马俑相距约 0.65km，是同一景区里的两段体验，却被拆到 D5/D6）。
#: 演出比餐饮的「同址」宽松一档：同一景区步行可达即算同场馆。
SHOW_VENUE_KM = 2.0


def is_block_identity(category: object, name: object) -> bool:
    """街区宿主身份：品类 citywalk 或名字带主题街区/街区/步行街语素。"""
    if str(category or "").strip() == "citywalk":
        return True
    return bool(_STREET_DISTRICT_RE.search(str(name or "")))


def is_show_guest(category: object, best_visit_time: object) -> bool:
    """演出/场馆体验：entertainment 或 best_visit_time=show。"""
    if str(category or "").strip() == "entertainment":
        return True
    return str(best_visit_time or "").strip().lower() == "show"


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


def _nearest_host(
    guest: "CandidateItem",
    hosts: list[tuple["CandidateItem", tuple[float, float]]],
    *,
    radius_km: float,
) -> Optional[str]:
    cid = str(getattr(guest, "cid", "") or "")
    gxy = _candidate_xy(guest)
    if not cid or gxy is None:
        return None
    gcity = _norm_city(getattr(guest, "city", None))
    best: Optional[tuple[int, float, str]] = None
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
        if km > radius_km:
            continue
        # requested host 优先于 fill（演出应贴用户点名的景点），再比距离。
        requested = 0 if getattr(host, "rid", None) else 1
        key = (requested, km, str(getattr(host, "cid", "")))
        if best is None or key < best:
            best = key
    return best[2] if best is not None else None


def same_venue_host_map(
    candidates: Iterable["CandidateItem"],
) -> dict[str, str]:
    """体验 cid → 同址宿主 cid（同城 x 距离，最近/requested 宿主优先）。

    两类体验（2026-12-05）：
    - 声明场次宴秀（food + `xx:xx场`）→ 街区宿主，≤ SAME_VENUE_KM；
    - 演出/场馆（entertainment / best_visit_time=show）→ 同景区非餐非宿
      宿主，≤ SHOW_VENUE_KM（《秦俑情》↔兵马俑 0.65km）。
    普通餐/普通景点/缺坐标不参与；已有显式 `same_venue` 不覆盖。
    """
    cands = list(candidates)
    block_hosts: list[tuple["CandidateItem", tuple[float, float]]] = []
    site_hosts: list[tuple["CandidateItem", tuple[float, float]]] = []
    for cand in cands:
        xy = _candidate_xy(cand)
        if xy is None:
            continue
        category = getattr(cand, "category", None)
        if is_block_identity(category, getattr(cand, "name", None)):
            block_hosts.append((cand, xy))
        if str(category or "").strip() not in ("food", "hotel", "transport") and not (
            is_show_guest(category, getattr(cand, "best_visit_time", None))
        ):
            site_hosts.append((cand, xy))
    if not block_hosts and not site_hosts:
        return {}
    out: dict[str, str] = {}
    for guest in cands:
        cid = str(getattr(guest, "cid", "") or "")
        if not cid or getattr(guest, "same_venue", None):
            continue
        category = getattr(guest, "category", None)
        if is_session_banquet(
            category,
            getattr(guest, "name", None),
            getattr(guest, "opening_hours", None),
        ):
            host = _nearest_host(guest, block_hosts, radius_km=SAME_VENUE_KM)
        elif is_show_guest(category, getattr(guest, "best_visit_time", None)):
            host = _nearest_host(guest, site_hosts, radius_km=SHOW_VENUE_KM)
        else:
            host = None
        if host is not None:
            out[cid] = host
    return out
