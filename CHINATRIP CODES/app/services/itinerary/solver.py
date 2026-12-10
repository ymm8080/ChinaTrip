"""CP-SAT itinerary solver (design v2.0 §6.9).

Division of labour: the LLM owns understanding and POI selection; this
module owns feasibility and optimality of the schedule. Each visit is an
interval variable in the optional domain 08:00-21:00 with hard
constraints (opening-hour windows, no-overlap, intercity buffers around
fixed transfers, iron rule 19 pins) and a soft objective: minimise total
adjacent-pair travel when a matrix is supplied, else minimise makespan.

Degradation contract (§6.9): ``None`` = infeasible or no solution within
the time budget -> the caller falls back to the LLM self-repair chain
(<= 3 rounds). No partial day is ever returned.
"""

from __future__ import annotations

import logging
import math
import os
import re
from datetime import time
from typing import NamedTuple

from ortools.sat.python import cp_model

from app.services.itinerary.models import (
    ARRIVAL_STOP_FLOOR_MINUTES,
    INTERCITY_BUFFER_MINUTES,
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    PoiHours,
    TransferItem,
    UnplacedCandidate,
    VisitItem,
    arrival_buffer_minutes,
    arrival_floor_minutes,
    departure_buffer_minutes,
)
from app.services.restaurants import (
    LUNCH_DURATION_FLOOR_MINUTES,
    LUNCH_START_EARLIEST,
    LUNCH_START_LATEST,
    is_dinner_placeholder,
    is_lunch_placeholder,
)

logger = logging.getLogger(__name__)

#: Visits may be placed anywhere in [08:30, 21:00] (minutes since midnight).
# 2026-11-14 用户拍板：日始改 08:30（原 09:00——「北京 2 天」文本第一天
# 天安门+故宫+长城 390 分钟，9 点起根本装不下）；交通除外——车次/航班
# 时刻是客观固定窗，不受此日始钳制（火车 8 点出发照常）。
DAY_START_MINUTES = 8 * 60 + 30
DAY_END_MINUTES = 21 * 60
#: 酒店卡（回酒店·夜间休息/从酒店出发）不是可排条目（2026-11-14 用户
#: 拍板「hotel night-rest cards SHOULD eat the 21:00 sightseeing cap」）：
#: 观光 21:00 日终闸对一切可排条目生效，酒店卡只作**固定占用窗**参与
#: （CP NoOverlap / 插入 occupied），不进 _visit_spec 可行域——20:30 夜卡
#: 若按普通条目判域会越出 hi=21:00-dur 把整日判死（故宫灰卡案根因）。
#: 晚场演出可突破日终（2026-11-11 用户拍板「晚二场信息可以显示出来」）：
#: 场次点窗起点不受 DAY_END_MINUTES 回减约束——双晚场演出的第二晚场
#: （常见 21:10/21:35/21:40 量级）此前被场次上界滤掉，只剩首晚场可排。
#: 观光/餐宿仍按 DAY_END_MINUTES 收口不变。
SHOW_SESSION_LATEST_MINUTES = 23 * 60
#: 无场次 SHOW 的下午/晚场下界（2026-11-11 用户拍板「无场次 SHOW 设成
#: 可以下午或者晚上」）：解析不出真场次、也非「以当日公告/现场为准」的
#: 演出，落位域自中午起开——下午或晚上由 makespan/场次偏好/簇锚决定，
#: 不钉晚场点，也不回落日始 9 点（那样会重演「无场次演出排成晨卡」）。
SHOW_AFTERNOON_START_MINUTES = 12 * 60
#: 场次不可知语素（2026-11-11 用户拍板「以当日现场为准的宴会或者 SHOW
#: 设成晚上」）：当日场次点解析不出、且文案自称以公告/现场为准的演出，
#: 按 DEFAULT_SHOW_SESSION_MINUTES 默认晚场落。注意「场次随排期」不在此
#: 列——它归「无场次 SHOW」档，走下午或晚上。
_TBA_SESSION_MARKS = (
    "以当日公告为准",
    "以当日现场为准",
    "以现场公告为准",
)
#: 无场次 SHOW 的默认晚场起点（2026-11-11 拍板「以当日公告为准的 SHOW
#: 默认为晚上 19:30」）。
DEFAULT_SHOW_SESSION_MINUTES = 19 * 60 + 30
#: Fallback when an item carries no duration.
DEFAULT_VISIT_MINUTES = 60
#: Fallback when the travel matrix has no entry for an ordered pair.
DEFAULT_TRAVEL_MINUTES = 30
# 0009 / 8.2.1：best_visit_time 枚举 → 时段窗（分钟，[起, 止)）。表内不收
# "any"：字段为 None/"any"/未知脏值时查表落空，按全天窗处理不约束。
_BEST_VISIT_WINDOWS: dict[str, tuple[int, int]] = {
    "morning": (8 * 60 + 30, 12 * 60),  # 08:30-12:00（随日始，2026-11-14）
    "afternoon": (12 * 60, 17 * 60),  # 12:00-17:00
    "evening": (17 * 60, 21 * 60),  # 17:00-21:00（夜景自动排晚上）
    "sunset": (16 * 60, 19 * 60),  # 16:00-19:00 近似窗
    "sunrise": (8 * 60 + 30, 10 * 60),  # 08:30-10:00 近似窗（随日始）
}

#: 演出三档分流（2026-11-11 拍板，取代 2026-11-06「无场次演出按正常景点
#: 排」——那条实际让无场次演出随日始落到 09:00）：带真场次（约xx:xx 串）的
#: 走场次点窗通道；自称「以当日公告/现场为准」的无场次 SHOW 回落 19:30
#: 默认晚场；其余无场次 SHOW 落位域自中午起开，下午或晚上皆可。
#: 全天滚动型街区（约10:00-21:00 / 约xx:00起）不是场次点，归第三档。


def _is_show(item: VisitItem) -> bool:
    return item.best_visit_time == "show" or item.category == "entertainment"


#: 宴秀语素（2026-11-08 拍板「宴秀卡已有 SHOW 的意思，就不应再排同址伴场
#: 演出」）：36 城宴会普查 curated 行名/营业时段带宴秀语素=含演出的宴席
#: ——本身就是当晚那场「show」，占晚餐槽不可再叠演出。失重餐厅类 curated
#: 无宴秀语素不误伤；非 curated 普通餐厅名带宴不认（宁漏勿错）。
BANQUET_SHOW_TEXT_MARKS = (
    "宴",
    "餐秀",
    "宴秀",
    "伴宴",
    "演艺",
    "宴舞",
    "乐舞",
    "晚宴秀",
)


def is_show_banquet_item(item: VisitItem) -> bool:
    """宴秀条目（与 plan._is_show_banquet_item 同口径唯一定义点）：声明了
    场次的宴秀按场次落（2026-11-12「声明场次的宴秀按场次落」）——此前
    solver 只给 _is_show 开场次点窗，宴秀卡（food 类）声明的午宴/晚宴
    场次被无视，v0 按普通餐卡塞任意时刻（12:15 午餐），声明场次形同虚设。"""
    if str(item.category or "") != "food":
        return False
    if not str(item.poi_id or "").startswith("curated:"):
        return False
    text = f"{item.name or ''}|{item.opening_hours or ''}"
    return any(m in text for m in BANQUET_SHOW_TEXT_MARKS)


#: 夜游/游船体验语素（2026-11-29 上海黄浦江游览案）：**单一事实源**——
#: plan（legacy 选点/收尾桶，dict 形态）、trip_solver.live（引擎缝池外
#: 补扫）与入场闸豁免（is_night_cruise_item）都从本模块取词元组/信号核，
#: 不再各抄一份。「黄浦江游/浦江游览」承接名里不含「船」字的码头行
#: （十六铺/东方明珠码头）。
NIGHT_CRUISE_NAME_MARKS = (
    "游船",
    "游轮",
    "游艇",
    "夜游",
    "浦江游览",
    "黄浦江游",
)
NIGHT_CRUISE_HOURS_MARKS = ("夜游", "夜航", "夜场", "夜班船")
NIGHT_CRUISE_EVENING_TIME_MARKS = ("18:", "19:", "20:", "21:", "22:", "23:")
NIGHT_CRUISE_OPEN_EVENING_MARKS = ("19:", "20:", "21:", "22:", "23:")


def night_cruise_signal(name: str, opening_hours: str, best_visit_time: str) -> bool:
    """夜游/游船运营形态信号核（无演出互斥——互斥留在各调用侧）：名含
    「夜游」/营业文本含夜游·夜航·夜场·夜班船段=直认；bvt=evening/night
    须再证——hours 空=回填层真值直认，hours 在场须有 ≥18 点时刻佐证
    （西湖外事游船 bvt=evening 而营业 08:00-17:00 反例不收）。
    bvt=any 时营业明示晚间运营（收盘 ≥19 点）也收：外秦淮河游船
    （16:00-19:00/20:00，夫子庙夜航主流产品）案；纯日间船（玄武湖
    17:30 闭园）不收。"""
    if not any(m in name for m in NIGHT_CRUISE_NAME_MARKS):
        return False
    if "夜游" in name or any(m in opening_hours for m in NIGHT_CRUISE_HOURS_MARKS):
        return True
    bvt = str(best_visit_time or "").strip().lower()
    if bvt in ("evening", "night"):
        if not opening_hours:
            return True
        if any(t in opening_hours for t in NIGHT_CRUISE_EVENING_TIME_MARKS):
            return True
    # R60b：bvt=any 的船，营业明示晚间运营（收盘 ≥19 点）也算夜航向——
    # 外秦淮河游船（16:00-19:00/20:00，夫子庙夜航主流产品，bvt=any）案；
    # 纯日间船（北海公园游船无时段、玄武湖 17:30 闭园）仍不收。
    if any(t in opening_hours for t in NIGHT_CRUISE_OPEN_EVENING_MARKS):
        return True
    return False


def is_night_cruise_item(item: VisitItem) -> bool:
    """夜游/游船体验条目（演出条目不重复命中，_is_show 已有通道）。"""
    if _is_show(item):
        return False
    return night_cruise_signal(
        str(item.name or ""),
        str(item.opening_hours or ""),
        str(item.best_visit_time or ""),
    )


#: 同址圈（2026-11-12 用户拍板「近距离地址的街区和景点天然相容的...特别
#: 是餐厅的地址就在街区里」）：≤此半径的一张 food 卡与一张非餐卡=同院/
#: 同址——food 卡时段可整体嵌进宿主卡窗（街区时间包含餐厅时间），不判
#: 双订、不记走行。比 NEAR_SAMEDAY_KM(5km 同片区)严：嵌套是时间包含
#: 语义，只认物理上在一起的同址对。
SAME_VENUE_KM = 0.5
#: 同址嵌套强偏好量纲（同软罚档）：声明场次餐嵌进街区/景点窗内 优先于
#: 独立餐位——「街区天然有餐饮，不应该互斥相撞。他们可以融合的啊。」
#: 只作用于声明场次餐（fusion_food_nested 口径）；普通餐卡不占宿主窗。
FUSION_NEST_BONUS = 10_000


def is_same_venue_food_pair(a: VisitItem, b: VisitItem) -> bool:
    """同址餐饮融合对（唯一定义点，rules/plan 读侧引用）：恰一张 food 卡
    + 一张同址（≤SAME_VENUE_KM）非餐非酒店卡。缺坐标/双双餐卡/宿主为
    酒店（入住卡非游览宿主）均不认。"""
    a_food = (a.category or "") == "food"
    b_food = (b.category or "") == "food"
    if a_food == b_food:
        return False
    food = a if a_food else b
    host = b if a_food else a
    if (host.category or "") == "hotel":
        return False
    # 2026-11-14 拍板：占位餐卡无坐标，同址判回退 anchor_location（上一站/
    # 宿主锚）——空白餐卡可嵌进同址观光宿主窗（餐卡不独占景点外时间）。
    food_loc = food.location or food.anchor_location
    if food_loc is None or host.location is None:
        return False
    return _haversine_km(food_loc, host.location) <= SAME_VENUE_KM


def fusion_food_nested(
    a: VisitItem,
    b: VisitItem,
    a_span: tuple[int, int],
    b_span: tuple[int, int],
) -> bool:
    """同址融合嵌套判定：food 端被宿主端完整包含（街区时间里包含餐厅
    时间）。部分重叠（餐溢出宿主窗尾）不豁免——人已出门在路上，按双订
    判。时段元组=分钟-of-day，a/b 任意顺序。

    2026-11-14 拍板（覆写 2026-11-12「只认声明场次餐」口径）：餐卡不独占
    景点时间——同址且整段被宿主观光窗包含即嵌套（用户在游览途中用餐是
    常态，CityWalk+餐组合口径推广到全部景点）；部分溢出宿主窗尾仍按双订
    判（人已出门在路上）。
    """
    if not is_same_venue_food_pair(a, b):
        return False
    if (a.category or "") == "food":
        food_span, host_span = a_span, b_span
    else:
        food_span, host_span = b_span, a_span
    fs, fe = food_span
    hs, he = host_span
    return hs <= fs and fe <= he


#: 演出场次串「多场（约15:00/20:00，旺季加场至4场）」「傍晚/晚间场（约
#: 17:30/19:30两场）」——场次列表是真值源（23552b5 show_sessions 刷新
#: 管线写入 opening_hours 列）。
_SESSION_LIST_RE = re.compile(r"约\s*((?:\d{1,2}:\d{2}\s*[/、,]\s*)+\d{1,2}:\d{2})")
#: 单场声明「约19:30一场」「约20:00一场，旺季加场」「演出季约20:00，旺季
#: 加16:00场」——2026-11-11 补口根因：列表式要求 ≥2 个点，仅夜场单场演出
#: 解析出空表 → 落「无场次按正常景点排」（2026-11-06 拍板）→ 钉到
#: DAY_START 09:00。排除区间（约10:00-21:00 滚动剧场）与「约19:00起」
#: （滚动街区）——二者是开放窗不是场次点。
_SESSION_SINGLE_RE = re.compile(
    r"约\s*(\d{1,2}:\d{2})(?!\s*[-–~—至]\s*\d{1,2}:\d{2})(?!\s*起)"
)
#: 时刻后紧跟「场」即场次声明（2026-11-12 补口根因：宴秀卡「午宴12:30
#: 场；晚宴18:30场」「旺季加16:00场」等文案无「约」前缀，列表/单场两式
# 皆漏 → 解析空表 → 落无场次餐槽任意时刻，声明场次形同虚设——「19:30
# 开始的演出放到 9:30 场」同族病灶）。区间（10:00-21:00）与「约19:30一
# 场」（隔「一」字）天然不匹配。
_SESSION_FIELD_RE = re.compile(r"(\d{1,2}):(\d{2})\s*场")
_SESSION_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")


def show_session_starts(text: str | None) -> list[int]:
    """opening_hours 场次串 → 当日场次起点分钟表（升序去重）；解析不出回空。

    2026-10-31 上午空排事故根因之一：S5 把一切演出钉死 20:10-20:45
    晚场，白天多场演出（如《复活的军团》约11:10/12:00/13:40/16:20/
    17:10）同日多场被硬塞同一个 35 分钟晚窗 → 单日不可行 → 整单降级。
    场次表存在时 solver 应按真场次开窗（_visit_spec 场次点窗通道）。
    """
    if not text:
        return []
    starts: list[int] = []
    for m in _SESSION_LIST_RE.finditer(text):
        for hh, mm in _SESSION_TIME_RE.findall(m.group(1)):
            t = int(hh) * 60 + int(mm)
            if DAY_START_MINUTES <= t <= SHOW_SESSION_LATEST_MINUTES:
                starts.append(t)
    for m in _SESSION_SINGLE_RE.finditer(text):
        hh, mm = m.group(1).split(":")
        t = int(hh) * 60 + int(mm)
        if DAY_START_MINUTES <= t <= SHOW_SESSION_LATEST_MINUTES:
            starts.append(t)
    for m in _SESSION_FIELD_RE.finditer(text):
        t = int(m.group(1)) * 60 + int(m.group(2))
        if DAY_START_MINUTES <= t <= SHOW_SESSION_LATEST_MINUTES:
            starts.append(t)
    return sorted(set(starts))


def _has_tba_session_mark(text: str | None) -> bool:
    return bool(text) and any(m in text for m in _TBA_SESSION_MARKS)


def is_sessionless_show(best_visit_time: str | None, opening_hours: str | None) -> bool:
    """无场次 SHOW（2026-11-11 用户拍板「无场次 SHOW 设成可以下午或者晚上」）。

    真场次解析不出、也不带「以当日公告/现场为准」语素的演出——落位域自
    SHOW_AFTERNOON_START_MINUTES 起开，下午或晚上皆可，不钉晚场点。
    """
    if (best_visit_time or "") != "show":
        return False
    return not show_session_starts(opening_hours) and not _has_tba_session_mark(
        opening_hours
    )


def effective_show_sessions(
    best_visit_time: str | None,
    opening_hours: str | None,
) -> list[int]:
    """SHOW 条目当日场次表：真场次优先；带「以当日公告/现场为准」语素的
    无场次 SHOW 回落 19:30 默认晚场（2026-11-11 用户拍板「以当日现场为准
    的宴会或者 SHOW 设成晚上」）。

    solver 的场次点窗通道与 plan.py 的兜底排程共用本函数，避免两条路径
    口径分叉（solver 钉 19:30、兜底仍按正常景点排到 09:00）。

    两档分流（2026-11-11 用户拍板）：**只有**自称以公告/现场为准的场次
    不可知演出回落默认晚场；其余无场次 SHOW 由 is_sessionless_show 识别，
    走下午或晚上域，不在本函数返回点窗。bvt!='show' 的 entertainment
    室内体验馆/游乐场不是 SHOW，回落 [] 仍按正常景点排。
    """
    starts = show_session_starts(opening_hours)
    if starts:
        return starts
    if (best_visit_time or "") == "show" and _has_tba_session_mark(opening_hours):
        return [DEFAULT_SHOW_SESSION_MINUTES]
    return []


#: 2026-10-31 用户拍板（城心簇古迹 17:00 入场事故）→ 2026-11-01 修正
#: （远郊大点 18:00 排期事故）→ 2026-11-03 再裁定（第1天城心大点
#: 18:43 排期事故）→ 2026-11-05 曾升级为「结束闸」（开场+时长≤16:30）
#: → **2026-11-07 用户再拍板（第5次重述）**：「观光须 16:00 前安排」
#: ——回归**开场闸**且收紧到 16:00：观光须 16:00 前开场，时长可以
#: 自然跨过 16:00，营业窗 + 日终 21:30 照卡（结束闸把 240min 级大块
#: 头压成「必须上午整块开场」，大型综合体类下午档结构性无解，故废）。
#: 转场/到达日一律适用——装不下就挪日，不在傍晚硬排。豁免：用户自
#: 钉且有时刻（铁律 19）、夜间属性点（best_visit_time=evening/
#: sunset/show）、仅晚间开放的场馆（全窗开 ≥17:00=夜游类）、餐饮/
#: 酒店/交通/演出类条目。大点另有 15:30 开场带（并列上限）。
#: 2026-11-17 用户三述「晚闸是 16:30」：16:00→16:30，拨回 2026-11-01 原拍板值。
_GENERIC_ENTRY_CAP_MINUTES = 16 * 60 + 30

# 大点三口径（2026-11-04 用户拍板「大型的旅游景区不适合放下午16:00。
# 超过80分钟的一般下午就放一个。然后搭配一个近距离的CITYWALK。当天
# 应该先排大点，再排轻点」）：「大点」=时长>80min、非街区
# （tier8=街区轻 CityWalk 不算大——它正是大点后面配的近游）的非餐/
# 酒店/演出观光点（夜属性/用户自钉有时刻豁免，同入场闸豁免面）。
# ① 开场闸加严：大点最晚 15:30 开场（16:00 起排的大点天黑前走不完；
#    普通点维持 16:30；晚开门豁免按各自闸值判）；
# ② 下午单大点：≥13:00 开场的大点每天 ≤1——软罚非硬闸，双下午大点
#    仅在无他档时出现（同「上午一个点」哲学，罚 >> 全天走行）；
# ③ 大点先排：同日「大点开场晚于轻点」的逆序对计罚（大点先、
#    轻点后）——插入/打磨双向对称，与插入次序无关。
BIG_SITE_MIN_MINUTES = 80
BIG_SITE_ENTRY_CAP_MINUTES = 16 * 60  # R12-H23 大点入场闸 16:00
AFTERNOON_START_MINUTES = 13 * 60
# 近距同日圈（2026-11-07 用户拍板 5km 口径，plan 兜底层 _NEAR_SAMEDAY_KM
# 同源——本常量是唯一真值，agent.plan 引用它）：圈内=同片区连游，大点
# 贴邻同日不再按「第二个下午大点」判死（2026-11-08 城心簇拆天案：城心
# 180min+90min 两贴邻大点同日被 CP/插入/打磨/评分四路计罚 → untimed
# → 挪日 → 让位链删件，拆天链起点在此收口）。
NEAR_SAMEDAY_KM = 5.0
# 紧簇半径（2026-11-08 城心簇拆天案三拍·类级防护）：同街区级紧簇员
# （≤2km）与近距同日圈分档——紧簇=「距离聚合都是近距离聚合优先」的
# 硬档（plan 认领紧簇伴排序/愈合同位交换/终装审计共用；agent.plan
# _TIGHT_CLUSTER_KM 引用本真值）。
TIGHT_CLUSTER_KM = 2.0
AFTERNOON_ONE_BIG_PENALTY = 10_000
BIG_FIRST_PENALTY = 10_000
# 头档距离规则（2026-11-05 拍板「心愿单或者高排序的景点根据距离远近
# 可以排早上第一个，或者下午第一个景点」；同日二裁「上午头档应给
# 优先级更高且离酒店更远的点」——优先级（钉>tier）定谁争头档，距离
# （远者）定胜负，且换位必须有距离证据、缺数据不换）：钉住未排或
# tier≤3 高排序的非餐/酒店/演出/夜属性观光点为「头档候选」——候选
# 应占当日首个观光位（上午头档），其余候选吃下午头档；候选间钉住
# 优先、tier 升序、距日内酒店锚距离降序（远者吃头档）。solver 双路
# 的逆序（非候选占候选前、候选占 P 前）计软罚（量纲同大点先排）；
# 兜底层另有同口径的上午头档置换与排序镜像
# （plan._morning_head_displacement / 兜底排序键）。
HEAD_FIRST_PENALTY = 10_000
# 远郊件上午开场（2026-11-15 用户拍板「远郊景点 BEST VISIT TIME MORNING」）：
# 远郊景点（装配期 item.remote，距城心 >_DAY_MIX_KM）是「当天唯一的一趟
# 远门」——最佳游览时段=上午：早出发、把整个白天交给它，回程不摸黑。三条
# 落地：①远郊件恒为头档候选（_is_head_candidate，先抢上午头档）；②12:00
# 后开场计软罚（与其它时段偏好同量纲 ×100）；③上午被钉住件/到达地板占死
# 时照付罚放行——软偏好绝不把远郊件判成排不下（与「上午一个点」同哲学）。
REMOTE_AFTERNOON_MINUTES = 12 * 60
REMOTE_AFTERNOON_PENALTY = 10_000
# 午餐软钉（2026-11-01 用户拍板修正：时刻最多提前或延后半小时、用餐
# 时长可缩短半小时）：初始排程的 12 点午餐锚是排程默认而非用户约束
# ——meal_flex=True（仅初次排程）时对 soft_pin 餐点开滑窗+时长区间
# （午餐另受 2026-11-03 拍板硬窗，见 _LUNCH_START_EARLIEST/LATEST）；
# 用户手钉（soft_pin=False）仍铁律 19 钉死。兜底层同口径的分层许可见
# plan._fallback_sequence_times。
# 系统餐软锚（2026-11-01 晚拍板「午饭/顺路餐厅/晚饭都不用钉死」）：系统
# 摆的餐件（午餐占位/自动顺路餐厅）pinned=False+soft_pin=True——非铁律
# 19（用户可拖/可改时/LLM 可挪），但排程域仍锚定落位：普通日 lo=hi=pin
# 零漂移，弹性日走软钉窗（午餐硬窗内滑+可缩至 30、晚餐 ±30 滑窗）；
# 完全无锚的自由餐会退回「10:30 排餐」事故（2026-10-25 评测集）。
_MEAL_FLEX_SLIDE_MINUTES = 30
_MEAL_FLEX_MIN_DURATION_MINUTES = 30
# 激活闸（2026-11-01）：当天存在 ≥150 分钟大点或 13:00 前场次的演出时
# 才动用软钉——普通日（60-120 分钟小点）零漂移（12:00 全时长），软钉
# 只在规则为之而设的场景（240 分钟级大点/12:30 场次挡午餐）生效。
_MEAL_FLEX_TRIGGER_DUR = 150
_LUNCH_PIN_FLEX_BEFORE_MIN = 15 * 60  # 15:00 前开餐的餐点才按午餐软钉
_EVENING_ONLY_OPEN_MINUTES = 17 * 60  # 仅晚间开放（夜游类）= 全窗开 ≥17:00
_EVENING_OK_CATEGORIES = {"food", "entertainment", "hotel", "transport"}
_EVENING_OK_BEST = {"evening", "sunset", "show"}

# 上午一个点（2026-11-03 用户规则「上午一般只排一个点」）：12 点前
# 开场的观光点（非餐/非酒店）每天 ≤1——排程偏好而非硬闸，双晨点仅在
# 无他档时出现（双 morning 窗点、场次绑死、用户多钉）。与「上午不许
# 空」（morning_fill + blank_morning 罚）合成「上午恰一个点」的完整
# 口径。CP 路径该罚 ×100 与走行目标同量纲；插入路径 10_000 压过单次
# 插入的走行差（≤百余分钟）。
MORNING_ONE_SITE_END_MINUTES = 12 * 60
MORNING_ONE_SITE_PENALTY = 10_000
# 演出场次偏好（2026-11-03 拍板「演出优先傍晚/晚场」）：场次起点
# ≥15:00 视为傍晚/晚场（首选），更早场次计软罚——演出若霸占上午会
# 连带触发「上午一个点」把其余观光点全罚到午后（Day4 远郊演出 11:00
# 事故形态）；上午名额留给观光点，演出收尾当日。晚场全不可行时照付
# 罚放行（软偏好不拦可行性）；用户钉住场次天然豁免（铁律 19：pinned
# 演出走锚点通道不进插入候选）。与 S5 无场次晚场默认 20:10 同哲学。
SHOW_LATE_SESSION_MINUTES = 15 * 60
SHOW_EARLY_SESSION_PENALTY = 10_000
# CITYWALK 下午场（2026-11-06 二拍「CITYWALK倾向于下午场。沉浸式主题
# 街区，倾向于下午四点以后第二场」）：普通街区（category=citywalk）开场
# 早于 13:00 计软罚；街区型演出块（名含「街区」的演出/娱乐/街区行——
# 沉浸式主题街区）开场早于 16:00 计软罚。与同日头拍「无场次
# 演出不默认晚场」正交：头拍废的是硬窗（20:10 开演域/17:00 地板），
# 本条是软倾向——早场物理可行时照付罚放行，不拦可行性；用户自钉有
# 时刻豁免（铁律 19）。CP ×100 与走行同量纲；插入路 10_000 压过单次
# 插入走行差。
CITYWALK_AFTERNOON_MINUTES = 13 * 60
THEME_BLOCK_AFTERNOON_MINUTES = 16 * 60
CITYWALK_AFTERNOON_PENALTY = 10_000
# 夜档贴排组合（2026-11-07 拍板「不是各排各卡，而是两卡贴排，作为一个
# SITE 排列组合」）：同日 ≤COMBO_BUNDLE_KM（贴邻圈口径）的夜档观光点
# （best_visit_time=evening/sunset/show，同 16:00 开场闸豁免面；用户自
# 钉有时刻豁免）与其最近邻普通观光点绑成一个排程单元——普通点紧贴在
# 夜档点开场前收尾（普通大点 13:00-16:00 → 主题街区 16:00-20:00 形
# 态），组合内部以走行分钟首尾相接，不吃上午头档；夜档点自身仍守
# 16:00 后开场倾向。物理装不下（转场窗/营业窗/餐窗卡死）时组合解绑，
# 两卡回普通插入各自落位，不拦当日可行性。
COMBO_BUNDLE_KM = 1.5
COMBO_GAP_PENALTY_PER_MIN = 200  # CP 路：组合内间隙/分钟（>走行×100，<平罚）
COMBO_ORDER_PENALTY = 10_000  # CP 路：夜档点先于同伴开场平罚（×100 同量纲）
COMBO_NIGHT_FLOOR_PENALTY = 10_000  # CP 路：组合夜档点 <16:00 开场平罚


def _is_morning_site(item: VisitItem) -> bool:
    """晨点判定（计费口径）：非餐/非酒店的观光/演出点（餐跟 12 点锚、
    入住卡非游览）；用户自钉且有时刻（铁律 19，同 generic_entry_cap 豁免
    面）不计——那是用户的安排不是引擎节奏，双钉双晨合法且不挤占后续
    自由点（2026-11-03 拍板组合：钉后大点仍进上午而非被罚到 16:30 后）。"""
    if item.pinned and item.start_time is not None:
        return False
    if item.fixed_sessions:
        # 升旗锚（flag_schedule 2026-11-14）：升旗是当日客观时刻不是引擎
        # 节奏选择，与用户钉同一豁免面——旗仪式后的晨点（如故宫）不再被
        # 「上午一个点」罚到午后，同钉后大点仍进上午的拍板组合。
        return False
    return (item.category or "") not in ("food", "hotel")


def _is_big_site(item: VisitItem) -> bool:
    """大点判定（2026-11-04 拍板口径，见 BIG_SITE_MIN_MINUTES 注块）：
    时长>80min、非街区（tier8）、非餐/酒店/演出、非夜属性的观光点；
    用户自钉且有时刻（铁律 19）不计。"""
    if item.pinned and item.start_time is not None:
        return False
    if (item.category or "") in (
        "food",
        "hotel",
        "entertainment",
        "transport",  # iter3：接驳/回城卡=乘车腿（对齐 TransferItem 语义）
        "transfer",
    ):
        return False
    if (item.best_visit_time or "") in _EVENING_OK_BEST:
        return False
    if item.tier == 8:
        return False
    return (item.duration_minutes or 0) > BIG_SITE_MIN_MINUTES


def _is_light_sight(item: VisitItem) -> bool:
    """轻点判定（大点先排的另一侧）：同豁免面、非大点的观光点——
    街区 tier8、≤80min 普通点、夜属性点都在内（大点应排在它们前面）。"""
    if item.pinned and item.start_time is not None:
        return False
    if (item.category or "") in ("food", "hotel", "entertainment"):
        return False
    return not _is_big_site(item)


def _is_theme_block(item: VisitItem) -> bool:
    """街区型演出块判定（2026-11-06 二拍「沉浸式主题街区倾向晚场」）：
    名含「街区」的演出/娱乐/街区行——沉浸式主题街区样本类，倾向
    16:00 后开场（日午后段第二场形态）。用户自钉有时刻（铁律 19）不
    计；普通餐食街（名无「街区」二字的美食街类）不在本判定内，走
    _is_citywalk 的 13:00 口径。同街族并卡后主卡名是锚站名（如邻近
    大点锚），「街区」在子站名上——2026-11-07 主题街区案：名与类别
    都扫到 stops 子站，族卡照样吃 16:00 后软罚。"""
    if item.pinned and item.start_time is not None:
        return False
    stops = list(item.stops or [])
    names = [(item.name or "")] + [(s.name or "") for s in stops]
    cats = [(item.category or "")] + [(s.category or "") for s in stops]
    if not any("街区" in n for n in names):
        return False
    return _is_show(item) or any(c in ("citywalk", "entertainment") for c in cats)


def _is_citywalk(item: VisitItem) -> bool:
    """普通街区判定（2026-11-06 二拍「CITYWALK倾向于下午场」）：
    category=citywalk 且非街区型演出块——美食街/古镇街区类，倾向
    13:00 后开场。用户自钉有时刻（铁律 19）不计。"""
    if (item.category or "") != "citywalk":
        return False
    return not _is_theme_block(item)


def _is_remote_visit(item: VisitItem) -> bool:
    """远郊件（2026-11-15 拍板「远郊景点 BEST VISIT TIME MORNING」）。

    判定只看装配期打标 ``item.remote``（``plan._mark_remote_visits`` 按距
    城心 >_DAY_MIX_KM 落标，与日间混排闸同口径）——solver 不查城心锚表、
    不重复算距离；用户自钉有时刻是用户的安排（铁律 19），不吃时段偏好。
    """
    # 铁律 19 只豁免用户手钉；引擎钉住的必去（pinned+must）照常算远郊，
    # 否则远郊必去永远拿不到上午头档（2026-11-15 二拍）。
    if item.pinned and not item.must and item.start_time is not None:
        return False
    return bool(item.remote)


def _is_head_candidate(item: VisitItem) -> bool:
    """头档候选判定（2026-11-05 拍板，见 HEAD_FIRST_PENALTY 注块）：钉住
    或 tier≤3 高排序、非餐/酒店/演出/夜属性。用户自钉有时刻（铁律 19）
    不参与——那是用户的安排；钉住未排在 solver 域即不可行（_visit_spec
    返 None 整日交兜底层置换），本判定在 solver 双路实际只见非钉候选。"""
    if item.pinned and item.start_time is not None:
        return False
    if (item.category or "") in ("food", "hotel", "entertainment"):
        return False
    if (item.best_visit_time or "") in _EVENING_OK_BEST:
        return False
    # 远郊件恒为头档候选（2026-11-15）：一天只跑那一趟远门，早出发——tier
    # 高低不改变「远者先走」。
    if item.remote:
        return True
    return bool(item.pinned) or (item.tier is not None and item.tier <= 3)


def _haversine_km(a: GeoPoint, b: GeoPoint) -> float:
    lo1, la1, lo2, la2 = map(math.radians, (a.lon, a.lat, b.lon, b.lat))
    dlo, dla = lo2 - lo1, la2 - la1
    h = math.sin(dla / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


def _adjacent_big_ids(bigs: list[VisitItem]) -> set[int]:
    """下午单大点贴邻豁免成员判定（2026-11-08 城心簇拆天案）：返回与
    当日另一大点直线 ≤NEAR_SAMEDAY_KM 的成员 id 集——圈内大点对=同
    片区连游，不计「第二个下午大点」（plan 兜底层 2026-11-07 城心簇
    同街大点案豁免的引擎侧镜像，CP/插入/打磨/评分四路共用）。缺坐标不
    豁免（保守）。"""
    ids: set[int] = set()
    for i in range(len(bigs)):
        if bigs[i].location is None:
            continue
        for j in range(i + 1, len(bigs)):
            if bigs[j].location is None:
                continue
            if _haversine_km(bigs[i].location, bigs[j].location) <= NEAR_SAMEDAY_KM:
                ids.add(id(bigs[i]))
                ids.add(id(bigs[j]))
    return ids


def tight_cluster_split_violations(days: list) -> list[str]:
    """终装紧簇审计（2026-11-08 城心簇拆天案三拍·类级防护）：检
    「距离聚合都是近距离聚合优先」不变量在成稿上的违例——紧簇员 v
    （与某日 D 内点位直线 ≤TIGHT_CLUSTER_KM）坐在别天，而 D 已满员
    （≥4 非演出参访）且坐着陌生人（与 D 其余点位全部 >NEAR_SAMEDAY_
    KM）。D 有空位时的拆分是认领梯子的合法结果（同日四拍「高 tier 地标
    要的」：tier 序合法占座不追改），不算违例；满员且无陌生人的拆分
    是容量所迫（4/日硬闸），也不算。违例=坐座顺序错：陌生人本该把
    座位让给紧簇员。缺坐标/演出/餐/酒店/交通件不参与。"""
    by_day: dict[int, list[VisitItem]] = {}
    for d in days:
        vs = [
            i
            for i in d.items
            if isinstance(i, VisitItem)
            and i.location is not None
            and not _is_show(i)
            and str(i.category or "") not in ("food", "hotel", "transport")
        ]
        by_day[d.day] = vs
    out: list[str] = []
    for d_day, vs in by_day.items():
        if len(vs) < 4:
            continue
        strangers = [
            w
            for w in vs
            if all(
                _haversine_km(w.location, o.location) > NEAR_SAMEDAY_KM
                for o in vs
                if o is not w
            )
        ]
        if not strangers:
            continue
        outsiders = [
            v
            for e_day, evs in by_day.items()
            if e_day != d_day
            for v in evs
            if any(
                _haversine_km(v.location, p.location) <= TIGHT_CLUSTER_KM for p in vs
            )
        ]
        for v in outsiders:
            out.append(
                f"day{d_day} 满员且坐着陌生人 "
                + "、".join(w.name for w in strangers)
                + f"，紧簇员「{v.name}」被拆到 day{v.day}"
            )
    return out


def _night_combo_pairs(specs: list["_VisitSpec"]) -> list[tuple[int, int]]:
    """夜档贴排组合对（2026-11-07 拍板「两卡贴排，作为一个 SITE 排列组
    合」）：夜档观光点（bvt=evening/sunset/show，同入场闸豁免面；2026-
    11-08 扩面：主题街区整类可作夜侧——「所有街区都可以作为夜场，也可
    以白天」；用户自钉有时刻豁免）与同日 ≤COMBO_BUNDLE_KM 的最近邻普
    通观光点（非餐/酒店/夜档/街区、非钉）各绑一对——返回 (a_idx,
    n_idx)，a=普通点应贴排在夜档点开场前收尾（普通大点 13:00-16:00 →
    主题街区 16:00-20:00 形态）。每夜档点至多绑最近一个；无坐标不绑。"""
    pairs: list[tuple[int, int]] = []
    for n_idx, sp_n in enumerate(specs):
        it_n = sp_n.item
        if it_n.pinned and it_n.start_time is not None:
            continue
        if (it_n.best_visit_time or "") not in _EVENING_OK_BEST and not _is_theme_block(
            it_n
        ):
            continue
        if (it_n.category or "") in ("food", "hotel"):
            continue
        if it_n.location is None:
            continue
        best: tuple[float, int] | None = None
        for a_idx, sp_a in enumerate(specs):
            it_a = sp_a.item
            if a_idx == n_idx:
                continue
            if (it_a.category or "") in ("food", "hotel"):
                continue
            if (it_a.best_visit_time or "") in _EVENING_OK_BEST:
                continue
            if _is_theme_block(it_a):
                continue  # 街区自己就是夜侧候选，不当白日锚
            if it_a.pinned and it_a.start_time is not None:
                continue
            if it_a.location is None:
                continue
            d = _haversine_km(it_a.location, it_n.location)
            if d > COMBO_BUNDLE_KM:
                continue
            if best is None or d < best[0]:
                best = (d, a_idx)
        if best is not None:
            pairs.append((best[1], n_idx))
    return pairs


_OPEN_FORM_ALLDAY_OPEN_MAX = 6 * 60
_OPEN_FORM_ALLDAY_CLOSE_MIN = 22 * 60
# 无营业窗行的开放形态豁免面（与 CP-SAT hours_caps.OPEN_FORM_CATEGORIES 同源）：
# 只有街区语义行豁免无窗晚闸；其余无窗行（hours 数据缺口）照吃 16:30/16:00。
_OPEN_FORM_CATEGORIES = frozenset({"citywalk", "street"})


def _hours_open_form(window: PoiHours | None) -> bool:
    """开放形态判定（2026-11-17 拍板「晚闸只管有明确开放时间的封闭
    景点」）：无营业窗（M50创意园/武康路类商业街、citywalk）或窗
    全天不设限（00:00-24:00/全天开放，新天地/田子坊类）→ True。
    库实测：开放街区行要么 hours 为空、要么 00:00-24:00；封闭景点
    （静安寺 07:30-18:00/豫园 09:00-16:30/观光塔 08:30-22:00）都是
    受限窗，不命中。"""
    if window is None:
        return True
    if window.windows:
        return all(
            _to_minutes(o) <= _OPEN_FORM_ALLDAY_OPEN_MAX
            and _to_minutes(c) >= _OPEN_FORM_ALLDAY_CLOSE_MIN
            for o, c in window.windows
        )
    if window.opens is None or window.closes is None:
        return True
    return (
        _to_minutes(window.opens) <= _OPEN_FORM_ALLDAY_OPEN_MAX
        and _to_minutes(window.closes) >= _OPEN_FORM_ALLDAY_CLOSE_MIN
    )


def _hours_evening_only(window: PoiHours | None) -> bool:
    """夜游类场馆：所有开放段都从 17:00 后才开始（白天无档，不豁免则
    永远排不进）。白天开到晚间的场馆（如 07:30-18:00）不再豁免——
    2026-11-01 用户裁定除夜游与演出外一律最晚 16:30 入场（旧口径
    「闭馆 ≥17:30 即豁免」废除）。"""
    if window is None:
        return False
    if window.windows:
        return all(
            _to_minutes(opens) >= _EVENING_ONLY_OPEN_MINUTES
            for opens, _ in window.windows
        )
    if window.opens is None:
        return False
    return _to_minutes(window.opens) >= _EVENING_ONLY_OPEN_MINUTES


def generic_entry_cap(item: VisitItem, window: PoiHours | None) -> int | None:
    """非演出观光点的最晚开场分钟数；None = 不设闸（豁免面见常量注释）。

    2026-11-07 用户再拍板（第 5 次重述）：16:00 闸为「开场闸」——观光
    须 16:00 前安排（开场），时长可以自然跨过 16:00，营业窗 + 日终
    21:30 照卡（2026-11-05 的「结束闸=开场+时长≤16:30」口径作废——
    它把 240min 级大块头压成「必须上午整块开场」，大型综合体类下午档
    结构性无解）。大点 15:30 开场带（2026-11-04）保留为并列上限。

    2026-11-17（用户拍板「晚闸是 16:30，适用于有明确开放时间的封闭
    景点；M50/武康路类商业街 citywalk 不是封闭景区没有开放时间，
    晚闸豁免」）：普通带 16:00→16:30。开放形态豁免只在删除层执行
    （plan._evict_evening_gate_breachers 本地 _hours_open_form 判定）
    ——排程内部带照旧，避免插入/头档排序面被重塑。
    """
    if item.pinned and item.start_time is not None:
        # 铁律 19：用户确认过的时刻优先于默认排程规则。系统必去钉可能
        # 落在排不上时间的条目上（降级日）——无时刻即无「用户确认时刻」
        # 可豁免，照常走闸（2026-11-01 远郊大点 pinned+未排被兜底甩到
        # 18:00（闭馆 17:00）事故根因）。
        return None
    if (item.best_visit_time or "") in _EVENING_OK_BEST:
        return None
    if (item.category or "") in _EVENING_OK_CATEGORIES:
        return None
    if _hours_evening_only(window):
        return None
    if is_night_cruise_item(item):
        # 夜游/游船体验（2026-11-29）：晚档收尾体验与夜属性点同豁免面——
        # 班次制营业文本（「日游11:00-17:45，夜游18:00-21:00」）的夜段
        # 不是封闭景区的日间入场语义，16:30 开场闸会把夜班锁死成日游档。
        return None
    if (item.best_visit_time or "") == "sunrise":
        # R12-H11 镜像（与引擎 hours_caps 同口径）：升旗卡=晨锁带
        # ≤08:30 开场（锚=升旗真值，_apply_flag_schedule 落时刻）
        return 8 * 60 + 30
    if _is_theme_block(item):
        # 主题街区整类开晚场（2026-11-08 拍板「所有街区都可以作为夜场，
        # 也可以白天」）：不吃白天开场闸/大点 15:30 带——主题街区 240min
        # citywalk 形态此前被当大点压 15:30、又被兜底塞进白天 12:30。
        # 「建议晚上」由规则 33 软偏好（≥16:00 开场倾向）+ 夜组贴排
        # 表达，不是硬闸；白天照排合法。
        return None
    if _hours_open_form(window) and (
        window is not None
        or (item.category or "") in _OPEN_FORM_CATEGORIES
        or any(w in (item.name or "") for w in ("街区", "胡同"))
    ):
        # R92（2026-12-10 用户令「尽量多排景点，夜游/外滩要排进晚间」）：
        # 排程层与出站两道闸、CP-SAT hours_caps 统一口径——显式全天窗
        # （00:00-24:00 等）与街区语义无窗行豁免 16:30/16:00 开场闸；其余
        # 无窗行（hours 数据缺口）照吃晚闸。夜晚收尾仍由
        # sightseeing_day_end_cap 21:00 日终闸收口。
        return None
    if _is_big_site(item):
        return BIG_SITE_ENTRY_CAP_MINUTES
    return _GENERIC_ENTRY_CAP_MINUTES


#: 日终闸不拦的非日间观光件类别（餐/住/交通/转场/演出）。真正进出城/
#: 班次的 TransferItem 不在 VisitItem 面，这里列 transport/transfer 只为
#: 兜底旧数据把交通占位写成 VisitItem 的情况。
_DAY_END_EXEMPT_CATEGORIES = frozenset(
    {"food", "hotel", "transport", "transfer", "entertainment"}
)


def sightseeing_day_end_cap(item: VisitItem) -> int | None:
    """观光件日终上限（2026-12-09 用户拍板）：日间观光须在 21:00 前收尾；
    None = 不受日终闸。

    与入场闸（generic_entry_cap）互补：入场闸管「几点前必须开场」，日终
    闸管「几点前必须结束」。夜属性（bvt=evening/sunset）**不豁免**——
    外滩这类夜景卡同样 21:00 收口（用户点名：可以排晚一点，但不能排过
    21:00 日终）。餐/住/交通/转场/演出、夜游班次、用户钉住时刻（铁律 19）
    不属于日间观光，返回 None 不拦。
    """
    if item.pinned and item.start_time is not None:
        return None
    if (item.category or "") in _DAY_END_EXEMPT_CATEGORIES:
        return None
    if (item.best_visit_time or "") == "show":
        return None
    if is_night_cruise_item(item):
        return None
    return DAY_END_MINUTES


def sightseeing_end_minutes(item: VisitItem) -> int | None:
    """观光卡收尾分钟（wrap-safe）：优先 ``start + 时长``；没有时长才退回
    ``end_time``，结束早于开始按跨午夜 +24h。

    为什么不复用 ``_item_end_minutes``：后者直接读 ``end_time`` 不回绕，
    20:30-00:30 这种卡会被读成「29 分钟收尾」，日终闸与越午夜闸都漏判。
    """
    if item.start_time is None:
        return None
    start = item.start_time.hour * 60 + item.start_time.minute
    dur = int(item.duration_minutes or 0)
    if dur > 0:
        return start + dur
    if item.end_time is not None:
        end = item.end_time.hour * 60 + item.end_time.minute
        return end + 24 * 60 if end < start else end
    return start


def enforce_sightseeing_day_end(
    plan: ItineraryPlan, *, demote_musts: bool = False
) -> list[str]:
    """观光 21:00 日终闸（**唯一实现**，2026-12-09 用户拍板）。

    日间观光须在 21:00 前收尾：``start >= 21:00`` 或 ``start + 时长 > 21:00``
    即越闸（餐/住/交通/转场/演出/夜游/钉住时刻由 sightseeing_day_end_cap
    豁免）。夜属性（bvt=evening/sunset）不豁免——外滩这类夜景卡同样收口。

    用户实报 it-579aa0f54e9c：Day4 长安十二时辰 21:29、Day8 M50 21:37——
    装配期右推（push_after_intercity/reseat/顺延）与出站自由餐填充都会把
    观光卡推过 21:00，而闸此前只在 API 收口跑一次、且在填充之前。计划级
    （agent.plan._evict_past_day_end_sights）、装配出口与交付副本共用本函数。

    R91 同口径（2026-12-05）：必去越闸不清场——清时刻留在行程内，交
    ``_audit_must_coverage`` 的 rescue 顶回白天窗；营救不了再诚实落
    unplaced。非必去直接移出转想排（reason=day_overflow）并披露。
    ``demote_musts=True`` 用于**交付副本**（已是终态、没有营救机会）：
    必去同样移入 unplaced，宁可明说排不下，也不交付 21:00 之后的假行程。
    幂等：清时刻/移出后不再命中。
    """
    evicted: list[tuple[int, VisitItem]] = []
    stripped_musts: list[VisitItem] = []
    for day in plan.days:
        keep = []
        for it in day.items:
            cap = (
                sightseeing_day_end_cap(it)
                if isinstance(it, VisitItem) and it.start_time is not None
                else None
            )
            if cap is not None:
                start = it.start_time.hour * 60 + it.start_time.minute
                end = sightseeing_end_minutes(it)
                if start >= cap or (end is not None and end > cap):
                    if getattr(it, "must", False) and not demote_musts:
                        it.start_time = None
                        it.end_time = None
                        stripped_musts.append(it)
                    else:
                        evicted.append((day.day, it))
                        continue
            keep.append(it)
        day.items = keep
    notes: list[str] = []
    for day_no, it in evicted:
        plan.unplaced = list(plan.unplaced or []) + [
            UnplacedCandidate(
                name=it.name,
                name_en=getattr(it, "name_en", None),
                poi_id=it.poi_id,
                category=it.category,
                duration_minutes=it.duration_minutes,
                location=it.location,
                city=it.city,
                day_hint=day_no,
                reason="day_overflow",
                best_visit_time=getattr(it, "best_visit_time", None),
            )
        ]
        notes.append(
            "第%d天「%s」排到了 21:00 日终之后，已移出行程转想排——"
            "可改约白天时段或指定其他天" % (day_no, it.name)
        )
    for it in stripped_musts:
        notes.append(
            "「%s」超出 21:00 日终（日间观光收尾闸），必去留在行程内待白天"
            "时段重排" % it.name
        )
    return notes


def _after_transfer_buffer(transfer: TransferItem, visit: VisitItem) -> int:
    """落地侧缓冲（2026-11-01 用户拍板「落地→酒店→到店 1 小时后出发；
    无酒店首停 ≥ 落地 2.5 小时」）：火车/飞机的到达侧，非餐/非酒店条目
    用 ARRIVAL_STOP_FLOOR_MINUTES 地板；酒店入住卡与餐饮沿用铁律 4 的
    90 分钟衔接缓冲；汽车/大巴双侧照旧 90。"""
    if transfer.mode not in ("train", "flight"):
        return INTERCITY_BUFFER_MINUTES
    if (visit.category or "") in ("hotel", "food"):
        # 酒店入住卡按落地缓冲落（飞机 2.5h/火车 2h，2026-11-14）
        return arrival_buffer_minutes(transfer.mode)
    return arrival_floor_minutes(transfer.mode)


def _norm_city_name(text: str | None) -> str:
    """城市侧闸用的城市规整（strip + 剥「市」尾）。"""
    return str(text or "").strip().removesuffix("市")


def _city_side(item: VisitItem, transfer: TransferItem) -> str | None:
    """转场城市侧闸（2026-11-02 沪→西安 15:38 火车、23:59 抵达案）：
    当天有城际转场时，条目只能落在其城市对应的物理段——到达城条目须
    在落地之后（"after"），出发城条目须在发车之前（"before"）。
    None = 不判：用户钉（铁律 19 优先于排程规则）、餐饮/酒店（餐位跟
    餐窗城、入住卡跟落地逻辑，各有专属城市口径）、城市缺信号、或条目
    城市与该腿两端都不一致（宁不加码，不可错拦）；退化腿（规整后
    from==to 且双端非空，环线大巴/脏数据）整腿不判——先匹配 to_city
    会把同城条目全判成 "after"，上午条目团灭、整天 None。
    """
    from_city = _norm_city_name(transfer.from_city)
    to_city = _norm_city_name(transfer.to_city)
    if from_city and to_city and from_city == to_city:
        return None
    if item.pinned:
        return None
    if (item.category or "") in ("food", "hotel"):
        return None
    vcity = _norm_city_name(item.city)
    if not vcity:
        return None
    if vcity == to_city:
        return "after"
    if vcity == from_city:
        return "before"
    return None


# 离城日上午闸（2026-11-03 拍板「LEAVING DATE IF TRAIN/BUS/FLIGHT IS IN
# THE AFTERNOON OR NIGHT, ARRANGE SITES IN THE MORNING BY DEFAULT / NO
# ARRANGEMENT」）：火车/大巴/飞机 ≥12:00（下午/夜晚）发车时，出发城条目
# 一律上午收尾（end ≤ min(12:00, 发车−90)），午后整段留白作赶车缓冲；
# <12:00（上午）发车整日无安排——cap=日始必令条目不可行，交挪日链迁走。
# 汽车腿时刻是引擎自排的弹性值不设闸（与 _after_transfer_buffer 的
# train/flight 专项口径同理）；用户钉（_city_side 已 None）与餐/酒店
# 天然豁免——铁律 19。
LEAVING_MORNING_END_MINUTES = 12 * 60
_LEAVING_DAY_MODES = frozenset({"train", "bus", "flight"})
#: 夜晚发车放开下午的门槛（2026-11-22 拍板）：≥18:00 发车收尾=发车−缓冲
_LEAVING_NIGHT_FREEDOM_MINUTES = 18 * 60


def _leaving_morning_cap(mode: str | None, dep_min: int) -> int | None:
    """出发城条目在离城日的最晚收尾分钟数；None = 不设上午闸。"""
    if (mode or "") not in _LEAVING_DAY_MODES:
        return None
    if dep_min < LEAVING_MORNING_END_MINUTES:
        return DAY_START_MINUTES
    # 夜晚发车放开下午（2026-11-22 拍板，北京 Day8 案）：≥18:00 发车不再
    # 一刀切正午收尾——21:30 航班把整个下午锁死空排（慕田峪被降级后
    # 13:00-19:00 谁也补不进）。改为「发车−缓冲」：21:30 航班 → 19:00
    # 收尾，午后空档交补点层按市区圈填近点。12:00-18:00 发车维持旧口径
    # min(12:00, 发车−缓冲)，午后留白赶车不变。
    if dep_min >= _LEAVING_NIGHT_FREEDOM_MINUTES:
        return dep_min - departure_buffer_minutes(mode)
    # 离城侧按交通方式留缓冲（飞机 2.5h / 火车 2h，2026-11-14）
    return min(LEAVING_MORNING_END_MINUTES, dep_min - departure_buffer_minutes(mode))


_MINUTES_PER_DAY = 24 * 60


class _VisitSpec(NamedTuple):
    """Solved layout parameters for one VisitItem."""

    item: VisitItem
    lo: int  # earliest feasible start (minutes)
    hi: int  # latest feasible start (minutes)
    dur: int  # interval size upper bound (minutes)
    # G3 多段开窗（午休闭馆）：非 None 时 start 必须落其中一段
    # （solve_day 用条件约束 + ExactlyOne 建模，段外不可行）。
    windows: list[tuple[int, int]] | None = None
    # 2026-11-01 午餐软钉：时长可缩短时的下界（0=固定 dur——常规条目）。
    # 必须排在 windows 之后：位置构造 (item, lo, hi, dur, multi, dur_lo)。
    dur_lo: int = 0


def _to_minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def _to_time(minutes: int) -> time:
    return time(minutes // 60, minutes % 60)


def _visit_spec(
    item: VisitItem,
    hours: dict[str, PoiHours],
    *,
    meal_flex: bool = False,
) -> _VisitSpec | None:
    """Compute the start domain for a visit; None = provably infeasible."""
    dur = item.duration_minutes
    if dur is None:
        dur = DEFAULT_VISIT_MINUTES
    if dur <= 0:
        return None

    # 观光日终 21:00 闸对所有可排条目生效（酒店卡不进本函数——它们由
    # 调用方按固定占用窗处理，2026-11-14 用户拍板）。
    lo, hi = DAY_START_MINUTES, DAY_END_MINUTES - dur
    dur_lo = 0  # 0=固定时长；软钉午餐在 pinned 分支激活区间下界
    # 8.2.1：时段属性先收窄开窗（lo=max(窗起, 08:00)、hi=min(窗止, 21:00)-
    # dur），再依次与营业时间窗、pinned 锚点收紧。未知枚举值按 "any" 处理
    # 不约束（防御库脏数据）；food 类条目不带该字段（plan.py 走 pinned 餐
    # 窗），天然不受影响。
    # 2026-10-31：带真场次的演出按场次点开窗（下方 multi 通道承载），
    # 不再吃晚场替换——白天多场演出不再被硬塞固定晚窗。
    # pinned 演出仍走原域（铁律 19：用户钉的时间优先于场次表）。
    # 2026-11-11 两档分流拍板：带「以当日公告/现场为准」语素的无场次 SHOW
    # 由 effective_show_sessions 回落 19:30 默认晚场（走下方场次点窗）；
    # 其余无场次 SHOW 由 is_sessionless_show 识别，走下午或晚上域（下方
    # lo 抬中午），不钉晚场点。bvt!='show' 的 entertainment 室内体验馆
    # 不是 SHOW，回落 [] 仍按正常景点逻辑，营业窗/入场闸照常收口。
    # 声明场次的宴秀同权（2026-11-12「声明场次的宴秀按场次落」）：此前
    # 宴秀卡（food 类 curated 宴）被排除在场次点窗之外，v0 按普通餐卡塞
    # 游标任意时刻（12:15 午餐），声明的午宴/晚宴场次形同虚设。无场次
    # 语素的宴秀 effective_show_sessions 回落 []，行为不变。系统软钉
    # （soft_pin）的宴秀同样开场次点窗——构造期钉的通用餐窗要让位声明
    # 场次；仅用户自钉（pinned 且非 soft_pin）按铁律 19 排除。
    show_sessions = (
        effective_show_sessions(item.best_visit_time, item.opening_hours)
        if (_is_show(item) or is_show_banquet_item(item))
        and not (item.pinned and not item.soft_pin)
        else []
    )
    # 时段窗全员同口径（2026-11-12 修）：主题街区「可夜可昼」（2026-11-08
    # 拍板）只管无显式时段标的行——库行自带 evening/sunset 标的（「默认
    # 是夜游」型，用户当日复申）照常吃窗；旧全域豁免让兜底把显式夜游街
    # 区塞进中午（十二时辰 12:30-16:30 案）。无标的行 .get 落空=None，
    # 豁免语义不变。
    best = _BEST_VISIT_WINDOWS.get(str(item.best_visit_time or "").strip().lower())
    if best is None and is_night_cruise_item(item):
        # R80（2026-12-02，R60c 残留收口）：夜游/游船信号件（bvt=any/缺省
        # 但名或营业含夜航证据，R60b 信号核收件）在 legacy CP 也吃 evening
        # 硬晚窗——与引擎 enrich R60b 钉窗（17:00-21:00）同口径，防「兜底/
        # 旧路径把珠江夜游排 15:35 早场」回潮。纯日间船被信号核挡在门外；
        # 夜段缺失的数据照下方 multi 段相交判不可行（诚实 unplaced，不硬掰）。
        best = _BEST_VISIT_WINDOWS["evening"]
    if best is not None:
        lo = max(lo, best[0])
        hi = min(hi, best[1] - dur)
    if not item.pinned and is_sessionless_show(
        item.best_visit_time, item.opening_hours
    ):
        # 无场次 SHOW 下午或晚上（2026-11-11 拍板）：落位域自中午起开，
        # 不再回落日始 9 点重演「无场次演出排成晨卡」。
        lo = max(lo, SHOW_AFTERNOON_START_MINUTES)
    window = hours.get(item.poi_id) if item.poi_id is not None else None
    cap = generic_entry_cap(item, window)
    if cap is not None:
        # 白天入场闸（2026-11-05 终裁=结束闸）：cap 已含时长回减，
        # 晚于它的开场必致 16:30 后仍在占用 → 不可行
        hi = min(hi, cap)
    multi: list[tuple[int, int]] | None = None
    if window is not None and window.windows:
        # G3：多段（如 09:00-12:00 + 13:30-17:00）——逐段与全天/best 窗
        # 相交，段内可行起点域 [seg_lo, seg_hi-dur]；存活段 >1 才多段建模。
        multi = []
        for opens, closes in window.windows:
            seg_lo = max(_to_minutes(opens), lo)
            seg_hi = min(_to_minutes(closes), hi + dur)
            if seg_lo <= seg_hi - dur:
                multi.append((seg_lo, seg_hi - dur))
        if not multi:
            return None
        lo, hi = min(s[0] for s in multi), max(s[1] for s in multi)
        if len(multi) == 1:
            lo, hi = multi[0]
            multi = None
    elif window is not None:
        lo = max(lo, _to_minutes(window.opens))
        hi = min(hi, _to_minutes(window.closes) - dur)

    if show_sessions:
        # 场次点窗：start 必恰落其中一个场次（段 (s, s)，G3 ExactlyOne 承载）
        multi = [(s, s) for s in show_sessions]
        # 晚二场可破日终（2026-11-11 拍板）：起点域须容得下最晚场次，否则
        # AddExactlyOne 与 start<=hi 互斥 → 整日不可行。只抬上界，观光/餐宿
        # 的 lo/hi 已由日终与入场闸收过口。
        hi = max(hi, max(show_sessions))

    # 系统餐软锚（2026-11-01 晚拍板「午饭/顺路餐厅/晚饭都不用钉死」）：
    # 未钉（pinned=False）但系统摆的餐件（soft_pin）仍以落位时刻为锚——
    # 不设铁律 19（用户可拖/可改时/LLM 可挪），但排程域锚定落位，防退
    # 回「10:30 排餐」自由漂移（2026-10-25 评测集事故）。
    soft_meal = (
        not item.pinned
        and item.soft_pin
        and (item.category or "") == "food"
        and item.start_time is not None
    )
    # 酒店入住卡同构软锚（2026-11-01 落地首停规则）：落位=到达酒店，
    # 排程域锚定不漂移；flex ±30 分支仍仅餐类，入住卡不参与。
    soft_hotel = (
        not item.pinned
        and item.soft_pin
        and (item.category or "") == "hotel"
        and item.start_time is not None
    )
    # 铁律 19 / 系统软锚。2026-11-17 修：pinned 是「必在」标记而非时刻
    # 契约——绑定层先钉名、_pin_musts_by_importance 后钉时，中间态会短暂
    # 出现 pinned+无时刻；旧契约在此整日判死，是「求解器未收敛」兜底披露
    # 全勤的根因（live 2/2 + 离线 replay 4/4：D2 三必去 pinned 无时刻 →
    # insertion/CP 双 None → 整体降级）。无时刻的钉没有可固定的锚——按
    # 普通可排条目走（仍必出现在输出、不吃钉豁免）；铁律 19 保护的是
    # 有时刻的钉（用户手钉），语义不变。soft_meal/soft_hotel 按定义
    # 必带时刻，不受影响。
    if (item.pinned and item.start_time is not None) or soft_meal or soft_hotel:
        pin = _to_minutes(item.start_time)
        # 声明场次优先于系统餐窗（2026-11-12 用户拍板「一族里有一项
        # 有了制约，移动是整个组合邻排一起移动的，不是中间随便插入
        # 时间」+「声明场次的宴秀按场次落」）：系统软钉（soft_pin）
        # 的宴秀卡声明了午宴/晚宴场次时，构造期钉的通用餐窗起点不是
        # 真值——场次表驱动落位，跳过钉点锚定。用户自钉（soft_pin=
        # False）仍铁律 19：钉点不在场次段内即不可行。
        session_driven = multi is not None and show_sessions and item.soft_pin
        # 日始 9 点（2026-10-31）是排程默认而非用户约束：用户自钉的
        # 早于日始的时刻照常生效（铁律 19 优先，validate_plan 另行提示）
        if not session_driven:
            if pin < lo:
                lo = pin
            if multi is not None:
                if not any(s[0] <= pin <= s[1] for s in multi):
                    return None
            elif not lo <= pin <= hi:
                return None
            if meal_flex and item.soft_pin and (item.category or "") == "food":
                # 软钉窗（仅初次排程 meal_flex=True）：午餐（<15:00 开餐且钉点
                # 在硬窗内）走开餐硬窗 [11:30, 12:30] + 时长可缩至 30
                # （2026-11-03 拍板；钉点已被挪出硬窗的不回拽，保可行）；
                # 其余 ±30 分钟滑窗（晚餐时长不变，2026-11-01 拍板「晚饭
                # 不用钉死」）。普通日/编辑路径 meal_flex=False → lo=hi=pin
                # 零漂移；用户手钉（soft_pin=False）照旧铁律 19 完全钉死。
                if pin < _LUNCH_PIN_FLEX_BEFORE_MIN and pin <= _to_minutes(
                    LUNCH_START_LATEST
                ):
                    lo = max(lo, _to_minutes(LUNCH_START_EARLIEST))
                    hi = min(hi, _to_minutes(LUNCH_START_LATEST))
                    dur_lo = LUNCH_DURATION_FLOOR_MINUTES
                else:
                    lo = max(lo, pin - _MEAL_FLEX_SLIDE_MINUTES)
                    hi = min(max(hi, pin), pin + _MEAL_FLEX_SLIDE_MINUTES)
                    if pin < _LUNCH_PIN_FLEX_BEFORE_MIN:
                        dur_lo = _MEAL_FLEX_MIN_DURATION_MINUTES
            else:
                lo = hi = pin
            multi = None

    # 升旗时刻锚（flag_schedule 设计 2026-11-14）：装配期按官方升降旗表
    # 打标的 fixed_sessions（仅天安门广场）——start 恰落升旗仪式时刻的
    # 完全钉死项，早于 DAY_START 日始（4:45-7:36 vs 8:30）也合法：镜像
    # 「晚二场可破日终」（上方 show_sessions 只抬上界）的口径，这里收紧
    # 成点域 [s, s]，CP/最廉插入两路都按完全钉死处理（插入路 spec.lo==
    # spec.hi 直进 occupied 锚块）。优先级（2026-11-14 用户拍板「数据库
    # 旗时最高优先级」）：旗时压过附加信息窗的默认起止时间输入（该输入
    # 以 pinned+start_time 落卡）——本块放在钉点分支之后，直接覆盖
    # lo/hi；钉位本身保留（卡不挪日不换序）。
    if item.fixed_sessions:
        flag_min = min(_to_minutes(t) for t in item.fixed_sessions)
        if flag_min > DAY_END_MINUTES - dur:
            return None  # 防御：坏数据不至于反过来拖垮整日排程
        lo = hi = flag_min
        multi = None

    if lo > hi:
        return None
    return _VisitSpec(item, lo, hi, dur, multi, dur_lo)


def _fixed_transfer_window(item: TransferItem) -> tuple[int, int] | None:
    """Resolve a transfer to a fixed (start, duration); None = unusable."""
    if item.start_time is None:
        return None
    ts = _to_minutes(item.start_time)
    if item.end_time is not None:
        te = _to_minutes(item.end_time)
        if te <= ts or te >= _MINUTES_PER_DAY:
            return None
        return ts, te - ts
    dur = item.duration_minutes
    if dur is None or dur <= 0 or ts + dur >= _MINUTES_PER_DAY:
        return None
    return ts, dur


def _travel_cost(
    a: VisitItem | TransferItem,
    b: VisitItem | TransferItem,
    matrix: dict[tuple[str, str], int],
) -> int:
    """Matrix lookup by poi_id pair, then item_id pair, else default.

    2026-11-17：段卡（TransferItem）没有 poi_id——getattr 防御，别让跨城日
    的交通卡把插入式排程整个崩掉（历史「solver raised」7 次的元凶：
    AttributeError: 'TransferItem' object has no attribute 'poi_id'）。
    """
    a_poi = getattr(a, "poi_id", None)
    b_poi = getattr(b, "poi_id", None)
    if a_poi is not None and b_poi is not None:
        cost = matrix.get((a_poi, b_poi))
        if cost is not None:
            return cost
    cost = matrix.get((a.item_id, b.item_id))
    if cost is not None:
        return cost
    return DEFAULT_TRAVEL_MINUTES


def _head_pick(
    specs: list["_VisitSpec"],
    travel_minutes: dict[tuple[str, str], int] | None,
) -> VisitItem | None:
    """头档候选 P（2026-11-05 头档距离规则）：钉住优先、tier 升序、距
    日内酒店锚（矩阵走行分钟，无锚/无矩阵记 0）降序、时长降序；无候选
    返回 None。"""
    cands = [sp.item for sp in specs if _is_head_candidate(sp.item)]
    if not cands:
        return None
    anchor = next(
        (sp.item for sp in specs if (sp.item.category or "") == "hotel"), None
    )

    def _dist(v: VisitItem) -> int:
        if (
            travel_minutes is None
            or anchor is None
            or anchor is v
            or anchor.location is None
            or v.location is None
        ):
            return 0
        return _travel_cost(anchor, v, travel_minutes)

    return min(
        cands,
        key=lambda v: (
            0 if v.pinned else 1,
            # 远郊件优先（2026-11-15）：同时候选里先给远门那趟排上午头档。
            0 if v.remote else 1,
            v.tier if v.tier is not None else 11,
            -_dist(v),
            -(v.duration_minutes or DEFAULT_VISIT_MINUTES),
        ),
    )


def _add_travel_objective(
    model: cp_model.CpModel,
    specs: list[_VisitSpec],
    starts: list[cp_model.IntVar],
    travel_minutes: dict[tuple[str, str], int],
    *,
    separate: bool = False,
    sizes: list[object] | None = None,
    meal_penalty: object = 0,
    morning_penalty: object = 0,
    show_penalty: object = 0,
    afternoon_penalty: object = 0,
    inversion_penalty: object = 0,
    head_penalty: object = 0,
    cw_penalty: object = 0,
    remote_late_penalty: object = 0,
    combo_penalty: object = 0,
) -> None:
    """Minimise total travel between chronologically adjacent visits.

    Ordering is modelled with an AddCircuit tour over a dummy depot: the
    tour (minus depot arcs) is the visit sequence; each non-depot arc
    forces its head to start after its tail ends, so the tour order and
    the chronological order coincide.

    separate=True（2026-10-30）：弧约束再叠加相邻两点的走行分钟——旧版
    只把 travel 计进目标函数、不进时序约束，日程排得出「上一场 09:30
    散场、7.3km 外下一场 09:30 开场」的零走行衔接。分离态不可行时
    solve_day 直接弃日交上层兜底（2026-11-03：不再回落 gap=0 背靠背）。
    """
    n = len(specs)
    arcs: list[tuple[int, int, cp_model.IntVar]] = []
    costs = []
    for j in range(n):  # depot -> first visit
        lit = model.NewBoolVar(f"first_{j}")
        arcs.append((0, j + 1, lit))
    for i in range(n):  # last visit -> depot
        lit = model.NewBoolVar(f"last_{i}")
        arcs.append((i + 1, 0, lit))
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            lit = model.NewBoolVar(f"arc_{i}_{j}")
            arcs.append((i + 1, j + 1, lit))
            costs.append(
                lit * _travel_cost(specs[i].item, specs[j].item, travel_minutes)
            )
            gap = (
                _travel_cost(specs[i].item, specs[j].item, travel_minutes)
                if separate
                else 0
            )
            sz_i = sizes[i] if sizes is not None else specs[i].dur
            model.Add(starts[j] >= starts[i] + sz_i + gap).OnlyEnforceIf(lit)
    model.AddCircuit(arcs)
    # 软钉餐偏离惩罚（2026-11-01 规则：±30/缩 30 是许可不是偏好）：
    # travel×100 权重主导——省 ≥2 走行分钟才值得动午餐。上午超点罚/
    # 演出早场罚已在调用侧 ×100，与 travel 同量纲直接相加。
    model.Minimize(
        sum(costs) * 100
        + meal_penalty
        + morning_penalty
        + show_penalty
        + afternoon_penalty
        + inversion_penalty
        + head_penalty
        + cw_penalty
        + remote_late_penalty
        + combo_penalty
    )


def _add_makespan_objective(
    model: cp_model.CpModel,
    specs: list[_VisitSpec],
    starts: list[cp_model.IntVar],
    transfers: list[tuple[TransferItem, int, int]],
    *,
    sizes: list[object] | None = None,
    meal_penalty: object = 0,
    morning_penalty: object = 0,
    show_penalty: object = 0,
    afternoon_penalty: object = 0,
    inversion_penalty: object = 0,
    head_penalty: object = 0,
    cw_penalty: object = 0,
    remote_late_penalty: object = 0,
    combo_penalty: object = 0,
) -> None:
    """Minimise the end of the last item of the day (earliest finish)."""
    # 弹性餐不计 makespan（2026-11-01）：餐不是日程的业务终点——缩餐/
    # 挪餐不再白嫖 makespan 收益；只有给参访腾结构空间时惩罚项才让位。
    # 纯餐日（无参访无交通）回退全员端点防空。
    _flexed = {i for i, sp in enumerate(specs) if sp.dur_lo and sp.dur_lo < sp.dur}
    _counted = [i for i in range(len(specs)) if i not in _flexed] or list(
        range(len(specs))
    )
    ends: list[cp_model.LinearExpr | int] = [
        starts[i] + (sizes[i] if sizes is not None else specs[i].dur) for i in _counted
    ]
    ends += [ts + tdur for _, ts, tdur in transfers]
    ub = max(
        [DAY_END_MINUTES]
        + [spec.hi + spec.dur for spec in specs]
        + [ts + tdur for _, ts, tdur in transfers]
    )
    makespan = model.NewIntVar(0, ub, "makespan")
    model.AddMaxEquality(makespan, ends)
    # 软钉餐偏离惩罚：makespan×100 权重主导（1 分钟 makespan > 最大偏离），
    # 无压力日零漂移+全时长。上午超点罚/演出早场罚（×100）优先于
    # makespan——「上午一个点」「演出优先傍晚/晚场」压过早收工偏好
    # （2026-11-03 拍板）。
    model.Minimize(
        makespan * 100
        + meal_penalty
        + morning_penalty
        + show_penalty
        + afternoon_penalty
        + inversion_penalty
        + head_penalty
        + cw_penalty
        + remote_late_penalty
        + combo_penalty
    )


def solve_day(
    day: DayPlan,
    *,
    poi_hours: list[PoiHours],
    travel_minutes: dict[tuple[str, str], int] | None = None,
    time_budget_seconds: float = 3.0,
    meal_flex: bool = False,
) -> DayPlan | None:
    """Order and time one day's items; None = infeasible or timed out.

    Every input item must appear in the output (no drops); if the full
    set cannot be scheduled the day fails atomically and None is
    returned so the caller can enter the §6.9 degradation chain.

    酒店卡（回酒店·夜间休息/从酒店出发）不是可排条目（2026-11-14 用户
    拍板「hotel night-rest cards SHOULD eat the 21:00 sightseeing cap」）：
    它们按固定占用窗进 NoOverlap（观光仍受 21:00 闸），不进 _visit_spec
    可行域——否则 20:30 夜卡越出 hi=21:00-dur 会把整日判死。
    """
    visits_all = [i for i in day.items if isinstance(i, VisitItem)]
    hotels = [(v) for v in visits_all if (v.category or "") == "hotel"]
    visits = [v for v in visits_all if (v.category or "") != "hotel"]
    transfers = [i for i in day.items if isinstance(i, TransferItem)]
    if not visits and not transfers:
        return day.model_copy(deep=True)

    # 白天入场闸 16:30 全天候适用（2026-11-03 用户重申；转场日让位
    # 废除）——到达城条目装不下白闸的由挪日链 (_reconcile/_sweep) 迁移。
    transfer_windows: list[tuple[TransferItem, int, int]] = []
    for item in transfers:
        window = _fixed_transfer_window(item)
        if window is None:
            return None
        transfer_windows.append((item, window[0], window[1]))

    hours = {h.poi_id: h for h in poi_hours}
    # 激活闸：大点或早场次当天才 flex（普通日零漂移）
    flex_day = meal_flex and (
        any((v.duration_minutes or 0) >= _MEAL_FLEX_TRIGGER_DUR for v in visits)
        or any(
            _is_show(v)
            and any(s <= 13 * 60 for s in show_session_starts(v.opening_hours))
            for v in visits
        )
    )
    specs: list[_VisitSpec] = []
    for item in visits:
        spec = _visit_spec(item, hours, meal_flex=flex_day)
        if spec is None:
            return None
        specs.append(spec)

    def _attempt(separate: bool):
        """Build + solve the day model once; (solver, status, starts)."""
        model = cp_model.CpModel()
        starts: list[cp_model.IntVar] = []
        # 2026-11-01 午餐软钉：可缩时长的条目 size 是 IntVar（[dur_lo,dur]），
        # 其余沿用固定 int——输出端按类型取值。
        sizes: list[cp_model.IntVar | int] = []
        intervals: list[cp_model.IntervalVar] = []
        for spec in specs:
            start = model.NewIntVar(spec.lo, spec.hi, f"start_{spec.item.item_id}")
            starts.append(start)
            if spec.windows:
                # G3 多段开窗：start 必落其中一段（条件约束 + ExactlyOne，
                # 标准解法——不引入 optional intervals，模型更简）
                presences = []
                for j, (wlo, whi) in enumerate(spec.windows):
                    in_win = model.NewBoolVar(f"inwin_{spec.item.item_id}_{j}")
                    model.Add(start >= wlo).OnlyEnforceIf(in_win)
                    model.Add(start <= whi).OnlyEnforceIf(in_win)
                    presences.append(in_win)
                model.AddExactlyOne(presences)
            if spec.dur_lo and spec.dur_lo < spec.dur:
                size = model.NewIntVar(
                    spec.dur_lo, spec.dur, f"dur_{spec.item.item_id}"
                )
                sizes.append(size)
                # 本版 ortools 不收「双变量和」作 end——显式 end 变量+等式
                end = model.NewIntVar(
                    spec.lo + spec.dur_lo,
                    spec.hi + spec.dur,
                    f"end_{spec.item.item_id}",
                )
                model.Add(end == start + size)
                intervals.append(
                    model.NewIntervalVar(start, size, end, f"visit_{spec.item.item_id}")
                )
            else:
                sizes.append(spec.dur)
                intervals.append(
                    model.NewIntervalVar(
                        start, spec.dur, start + spec.dur, f"visit_{spec.item.item_id}"
                    )
                )
        for item, ts, tdur in transfer_windows:
            intervals.append(
                model.NewIntervalVar(ts, tdur, ts + tdur, f"transfer_{item.item_id}")
            )
        # 酒店卡固定占用窗（2026-11-14：夜卡吃 21:00 闸但不判死整日）
        for h in hotels:
            if h.start_time is None:
                continue
            hs = _to_minutes(h.start_time)
            he = (
                _to_minutes(h.end_time)
                if h.end_time is not None
                else hs + int(h.duration_minutes or 60)
            )
            if he <= hs:
                continue
            intervals.append(
                model.NewIntervalVar(hs, he - hs, he, f"hotel_{h.item_id}")
            )
        model.AddNoOverlap(intervals)

        # Visits keep INTERCITY_BUFFER_MINUTES clear on both sides of a
        # transfer; 落地侧首停地板（2026-11-01）：火车/飞机到达侧首个
        # 观光 ≥ 落地 +150（入住卡/餐饮贴常规 90 衔接缓冲）。
        for spec, start, size in zip(specs, starts, sizes):
            for titem, ts, tdur in transfer_windows:
                after_buf = _after_transfer_buffer(titem, spec.item)
                side = _city_side(spec.item, titem)
                if side == "after":
                    # 城市侧闸：到达城条目只能落在落地之后
                    model.Add(start >= ts + tdur + after_buf)
                    continue
                if side == "before":
                    # 城市侧闸：出发城条目只能落在发车之前
                    model.Add(start + size <= ts - INTERCITY_BUFFER_MINUTES)
                    # 离城日上午闸（2026-11-03 拍板）：火车/大巴/飞机
                    # ≥12:00 发车时出发城条目一律上午收尾（午后留白赶车），
                    # <12:00 发车整日无安排——装不下交挪日链，不硬排午后。
                    mcap = _leaving_morning_cap(titem.mode, ts)
                    if mcap is not None:
                        model.Add(start + size <= mcap)
                    continue
                before = model.NewBoolVar(f"before_{spec.item.item_id}_{ts}")
                model.Add(start + size <= ts - INTERCITY_BUFFER_MINUTES).OnlyEnforceIf(
                    before
                )
                model.Add(start >= ts + tdur + after_buf).OnlyEnforceIf(before.Not())

        # 软钉餐偏离惩罚项：|start-pin| + (dur - size)（激活软钉的餐才有）
        penalty_terms: list[object] = []
        for spec, start, size in zip(specs, starts, sizes):
            if not (spec.dur_lo and spec.dur_lo < spec.dur):
                continue
            pin = _to_minutes(spec.item.start_time) if spec.item.start_time else None
            if pin is None:
                continue
            drift = model.NewIntVar(
                0, _MEAL_FLEX_SLIDE_MINUTES, f"mdrift_{spec.item.item_id}"
            )
            model.AddAbsEquality(drift, start - pin)
            penalty_terms.append(drift + (spec.dur - size))
        meal_penalty = sum(penalty_terms) if penalty_terms else 0
        # 上午一个点（2026-11-03 拍板）：晨点（<12:00 开场、非餐/非酒店）
        # 超出 1 个的部分计软罚（×100 与 travel 目标同量纲——罚 >> 全天
        # 走行，正常日单晨点零罚；双 morning 窗/多钉无他档时照付罚放行）。
        morning_lits: list[cp_model.IntVar] = []
        for spec, start in zip(specs, starts):
            if not _is_morning_site(spec.item):
                continue
            lit = model.NewBoolVar(f"morn_{spec.item.item_id}")
            model.Add(start < MORNING_ONE_SITE_END_MINUTES).OnlyEnforceIf(lit)
            model.Add(start >= MORNING_ONE_SITE_END_MINUTES).OnlyEnforceIf(lit.Not())
            morning_lits.append(lit)
        morning_penalty: object = 0
        if len(morning_lits) > 1:
            extra = model.NewIntVar(0, len(morning_lits) - 1, "morn_extra")
            model.AddMaxEquality(extra, [sum(morning_lits) - 1, 0])
            morning_penalty = extra * (MORNING_ONE_SITE_PENALTY * 100)
        # 下午单大点 + 大点先排（2026-11-04 拍板，见 BIG_SITE_MIN_MINUTES
        # 注块）：≥13:00 开场的大点超出 1 个、或大点开场晚于轻点的逆序
        # 对，均计软罚（×100 与走行同量纲；双下午大点/逆序仅在无他档时
        # 照付罚放行，同「上午一个点」哲学）。
        # 贴邻豁免（2026-11-08 城心簇拆天案）：近距同日圈内成对大点=
        # 同片区连游，不计入下午超点——CP/插入/打磨/评分与 plan 兜底
        # 五路同口径。CP 侧为静态判定（对内豁免不依赖开场时刻）。
        _aft_adj_exempt = _adjacent_big_ids(
            [sp.item for sp in specs if _is_big_site(sp.item)]
        )
        afternoon_lits: list[cp_model.IntVar] = []
        for spec, start in zip(specs, starts):
            if not _is_big_site(spec.item):
                continue
            if id(spec.item) in _aft_adj_exempt:
                continue
            lit = model.NewBoolVar(f"aft_{spec.item.item_id}")
            model.Add(start >= AFTERNOON_START_MINUTES).OnlyEnforceIf(lit)
            model.Add(start < AFTERNOON_START_MINUTES).OnlyEnforceIf(lit.Not())
            afternoon_lits.append(lit)
        afternoon_penalty: object = 0
        if len(afternoon_lits) > 1:
            extra = model.NewIntVar(0, len(afternoon_lits) - 1, "aft_extra")
            model.AddMaxEquality(extra, [sum(afternoon_lits) - 1, 0])
            afternoon_penalty = extra * (AFTERNOON_ONE_BIG_PENALTY * 100)
        inv_lits: list[cp_model.IntVar] = []
        for spec_i, start_i in zip(specs, starts):
            if not _is_big_site(spec_i.item):
                continue
            for spec_j, start_j in zip(specs, starts):
                if spec_i is spec_j or not _is_light_sight(spec_j.item):
                    continue
                lit = model.NewBoolVar(
                    f"inv_{spec_i.item.item_id}_{spec_j.item.item_id}"
                )
                model.Add(start_i > start_j).OnlyEnforceIf(lit)
                model.Add(start_i <= start_j).OnlyEnforceIf(lit.Not())
                inv_lits.append(lit)
        inversion_penalty = sum(inv_lits) * (BIG_FIRST_PENALTY * 100) if inv_lits else 0
        # 头档距离规则（2026-11-05 拍板，见 HEAD_FIRST_PENALTY 注块）：
        # 头档候选 P 必须是当日首个开场观光点——任一非餐/酒店条目开场
        # 早于 P 计罚（×100 与走行同量纲；P 上午物理不可行时罚为常数
        # 不改择优，软偏好不拦可行性，同「上午一个点」哲学）。
        head_penalty: object = 0
        head_p = _head_pick(specs, travel_minutes)
        if head_p is not None:
            p_idx = next(i for i, sp in enumerate(specs) if sp.item is head_p)
            head_lits: list[cp_model.IntVar] = []
            for i, (spec_o, start_o) in enumerate(zip(specs, starts)):
                if i == p_idx or (spec_o.item.category or "") in ("food", "hotel"):
                    continue
                lit = model.NewBoolVar(f"head_{spec_o.item.item_id}")
                model.Add(start_o < starts[p_idx]).OnlyEnforceIf(lit)
                model.Add(start_o >= starts[p_idx]).OnlyEnforceIf(lit.Not())
                head_lits.append(lit)
            head_penalty = (
                sum(head_lits) * (HEAD_FIRST_PENALTY * 100) if head_lits else 0
            )
        # 演出场次偏好（2026-11-03 拍板「演出优先傍晚/晚场」）：多场次
        # 演出落 <15:00 场次计软罚（×100 与 travel/makespan 同量纲）——
        # 晚场可行时上午留给观光点。纯早场演出 lit 恒 1（罚为常数不改
        # 择优）；全晚场/单场演出域内 lit 恒 0；pinned 演出场次是用户
        # 安排（铁律 19），不走本罚。
        show_early_lits: list[cp_model.IntVar] = []
        for spec, start in zip(specs, starts):
            if not (
                _is_show(spec.item)
                and not spec.item.pinned
                and show_session_starts(spec.item.opening_hours)
            ):
                continue
            lit = model.NewBoolVar(f"show_early_{spec.item.item_id}")
            model.Add(start < SHOW_LATE_SESSION_MINUTES).OnlyEnforceIf(lit)
            model.Add(start >= SHOW_LATE_SESSION_MINUTES).OnlyEnforceIf(lit.Not())
            show_early_lits.append(lit)
        show_penalty: object = 0
        if show_early_lits:
            show_penalty = sum(show_early_lits) * (SHOW_EARLY_SESSION_PENALTY * 100)
        # CITYWALK 下午场（2026-11-06 二拍，见 CITYWALK_AFTERNOON_MINUTES
        # 注块）：普通街区 <13:00、街区型演出块 <16:00 开场计软罚（×100
        # 与 travel/makespan 同量纲）——早场可行但无他档时 lit 恒 1 罚为
        # 常数不改择优，软偏好不拦可行性；pinned 有时刻已在判定内豁免。
        cw_lits: list[cp_model.IntVar] = []
        blk_lits: list[cp_model.IntVar] = []
        for spec, start in zip(specs, starts):
            if spec.item.pinned and spec.item.start_time is not None:
                continue
            if _is_theme_block(spec.item):
                lit = model.NewBoolVar(f"blk_{spec.item.item_id}")
                model.Add(start < THEME_BLOCK_AFTERNOON_MINUTES).OnlyEnforceIf(lit)
                model.Add(start >= THEME_BLOCK_AFTERNOON_MINUTES).OnlyEnforceIf(
                    lit.Not()
                )
                blk_lits.append(lit)
            elif _is_citywalk(spec.item):
                lit = model.NewBoolVar(f"cw_{spec.item.item_id}")
                model.Add(start < CITYWALK_AFTERNOON_MINUTES).OnlyEnforceIf(lit)
                model.Add(start >= CITYWALK_AFTERNOON_MINUTES).OnlyEnforceIf(lit.Not())
                cw_lits.append(lit)
        cw_penalty: object = (
            (sum(cw_lits) + sum(blk_lits)) * (CITYWALK_AFTERNOON_PENALTY * 100)
            if cw_lits or blk_lits
            else 0
        )
        # 远郊件上午开场（2026-11-15 拍板，见 REMOTE_AFTERNOON_MINUTES 注块）：
        # 远郊件 12:00 后开场计软罚（×100 与走行同量纲）。上午被钉住件/到达
        # 地板占死时 lit 恒 1、罚为常数不改择优——软偏好不拦可行性。
        remote_late_lits: list[cp_model.IntVar] = []
        for spec, start in zip(specs, starts):
            if not _is_remote_visit(spec.item):
                continue
            lit = model.NewBoolVar(f"rlate_{spec.item.item_id}")
            model.Add(start >= REMOTE_AFTERNOON_MINUTES).OnlyEnforceIf(lit)
            model.Add(start < REMOTE_AFTERNOON_MINUTES).OnlyEnforceIf(lit.Not())
            remote_late_lits.append(lit)
        remote_late_penalty: object = (
            sum(remote_late_lits) * (REMOTE_AFTERNOON_PENALTY * 100)
            if remote_late_lits
            else 0
        )
        # 夜档贴排组合（2026-11-07 拍板「两卡贴排，作为一个 SITE 排列组
        # 合」）：普通点须贴排在夜档点开场前收尾——顺序颠倒平罚 + 组合内
        # 间隙分钟罚 + 夜档点早于 16:00 开场平罚；物理不可行时照付罚放行
        # （软偏好不拦可行性，同「上午一个点」哲学）。
        combo_penalty: object = 0
        for a_idx, n_idx in _night_combo_pairs(specs):
            it_a, it_n = specs[a_idx].item, specs[n_idx].item
            lit_ord = model.NewBoolVar(f"cord_{it_a.item_id}_{it_n.item_id}")
            model.Add(starts[n_idx] >= starts[a_idx] + sizes[a_idx]).OnlyEnforceIf(
                lit_ord
            )
            model.Add(starts[n_idx] < starts[a_idx] + sizes[a_idx]).OnlyEnforceIf(
                lit_ord.Not()
            )
            gap = model.NewIntVar(
                0,
                max(DAY_END_MINUTES, max((s.hi for s in specs), default=0)),
                f"cgap_{it_a.item_id}_{it_n.item_id}",
            )
            model.Add(
                gap == starts[n_idx] - starts[a_idx] - sizes[a_idx]
            ).OnlyEnforceIf(lit_ord)
            lit_early = model.NewBoolVar(f"cfloor_{it_n.item_id}")
            model.Add(starts[n_idx] < THEME_BLOCK_AFTERNOON_MINUTES).OnlyEnforceIf(
                lit_early
            )
            model.Add(starts[n_idx] >= THEME_BLOCK_AFTERNOON_MINUTES).OnlyEnforceIf(
                lit_early.Not()
            )
            combo_penalty += (
                lit_ord * (COMBO_ORDER_PENALTY * 100)
                + gap * COMBO_GAP_PENALTY_PER_MIN
                + lit_early * (COMBO_NIGHT_FLOOR_PENALTY * 100)
            )
        if travel_minutes is not None and specs:
            _add_travel_objective(
                model,
                specs,
                starts,
                travel_minutes,
                separate=separate,
                sizes=sizes,
                meal_penalty=meal_penalty,
                morning_penalty=morning_penalty,
                show_penalty=show_penalty,
                afternoon_penalty=afternoon_penalty,
                inversion_penalty=inversion_penalty,
                head_penalty=head_penalty,
                cw_penalty=cw_penalty,
                remote_late_penalty=remote_late_penalty,
                combo_penalty=combo_penalty,
            )
        else:
            _add_makespan_objective(
                model,
                specs,
                starts,
                transfer_windows,
                sizes=sizes,
                meal_penalty=meal_penalty,
                morning_penalty=morning_penalty,
                show_penalty=show_penalty,
                afternoon_penalty=afternoon_penalty,
                inversion_penalty=inversion_penalty,
                head_penalty=head_penalty,
                cw_penalty=cw_penalty,
                remote_late_penalty=remote_late_penalty,
                combo_penalty=combo_penalty,
            )

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = time_budget_seconds
        solver.parameters.num_search_workers = 1  # deterministic schedules
        return solver, solver.Solve(model), starts, sizes

    solver, status, starts, sizes = _attempt(travel_minutes is not None and bool(specs))
    # 走行分离不可行（时段窗/转场缓冲卡死）不再回落 gap=0 背靠背语义
    # （2026-11-03 Day2 大点→城心大点 15:00 零车程事故拍板「零间隔不合法
    # 化」）：返回 None 交上层按日降级——_fallback_sequence_times 带腿
    # 重排、装不下留空披露（与 16:30 起始闸同口径）。
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None

    placed: list[tuple[int, VisitItem | TransferItem]] = []
    for spec, start, size in zip(specs, starts, sizes):
        s = solver.Value(start)
        d = solver.Value(size) if not isinstance(size, int) else size
        update: dict[str, object] = {
            "start_time": _to_time(s),
            "end_time": _to_time(s + d),
        }
        if d != spec.dur:
            # 午餐软钉缩时长：条目时长同步为实值（卡片/后续重排一致）
            update["duration_minutes"] = d
        placed.append((s, spec.item.model_copy(update=update)))
    for item, ts, tdur in transfer_windows:
        updates: dict[str, time] = {}
        if item.end_time is None:
            updates["end_time"] = _to_time(ts + tdur)
        placed.append((ts, item.model_copy(update=updates)))
    # 酒店卡原样回归输出（不参与排程，只作固定窗；2026-11-14 用户拍板）
    for h in hotels:
        placed.append(
            (24 * 60 + 1 if h.start_time is None else _to_minutes(h.start_time), h)
        )
    placed.sort(key=lambda pair: (pair[0], pair[1].item_id))
    return DayPlan(day=day.day, base_city=day.base_city, items=[i for _, i in placed])


def _candidate_starts(spec: "_VisitSpec") -> list[tuple[int, int]]:
    """条目可行起点域段（multi=场次点/多段窗，否则全天/best 域）。"""
    if spec.windows:
        return list(spec.windows)
    return [(spec.lo, spec.hi)]


def insertion_schedule_day(
    day: DayPlan,
    *,
    poi_hours: list[PoiHours],
    travel_minutes: dict[tuple[str, str], int] | None = None,
    meal_flex: bool = False,
) -> DayPlan | None:
    """锚点优先+最廉插入排时（PR2 主路，TTDP 经典做法）。

    2026-11-01《求解器升级建议》落地：确定性、零「不可行塌方」、O(n²)。
    ①锚点=transfers（±90 缓冲）+完全钉死项；②其余按时长降序最廉插入
    （所有空档×可行起点选「新增走行最小、并列最早」，窗/场次/入场闸/
    软钉餐位分层许可全判定）；③重定位打磨一轮。matrix 提供时相邻条目
    按走行分钟隔开（与 CP separate 模式同语义）；无 matrix 背靠背合法
    （NoOverlap 同语义）。None=当天有排不下的条目→调用方回落 CP。
    """
    visits_all = [i for i in day.items if isinstance(i, VisitItem)]
    # 酒店卡不是可排条目（2026-11-14 用户拍板）：只作固定占用窗，不进
    # _visit_spec 可行域（夜卡 20:30 若按普通条目判域会越出 21:00 闸把
    # 整日判不可行）。
    hotels = [v for v in visits_all if (v.category or "") == "hotel"]
    visits = [v for v in visits_all if (v.category or "") != "hotel"]
    transfers = [i for i in day.items if isinstance(i, TransferItem)]
    if not visits and not transfers:
        return day.model_copy(deep=True)

    # 白天入场闸 16:30 全天候适用（2026-11-03 用户重申；转场日让位
    # 废除）——到达城条目装不下白闸的由挪日链 (_reconcile/_sweep) 迁移。
    hours = {h.poi_id: h for h in poi_hours}
    flex_day = meal_flex and (
        any((v.duration_minutes or 0) >= _MEAL_FLEX_TRIGGER_DUR for v in visits)
        or any(
            _is_show(v)
            and any(s <= 13 * 60 for s in show_session_starts(v.opening_hours))
            for v in visits
        )
    )
    specs: list[_VisitSpec] = []
    for item in visits:
        spec = _visit_spec(item, hours, meal_flex=flex_day)
        if spec is None:
            return None
        specs.append(spec)

    day_end = 21 * 60 + 30  # 与 plan 兜底同口径（演出收尾可越 21:00）

    # ---- 头档距离规则（2026-11-05 拍板）：候选先插、距离降序 ----
    # P=最优先头档候选（钉住>tier 升序>距酒店锚降序>时长降序）；候选组
    # 排在最前插入，远的先吃上午头档。pinned 未排在 _visit_spec 已不可
    # 行（整日交兜底层置换），本组实际只有非钉 tier≤3 候选。
    _head_p = _head_pick(specs, travel_minutes)
    _head_anchor = next((h for h in hotels if h.start_time is not None), None)

    def _head_dist(s: _VisitSpec) -> int:
        if (
            travel_minutes is None
            or _head_anchor is None
            or not _is_head_candidate(s.item)
            or s.item is _head_anchor
            or _head_anchor.location is None
            or s.item.location is None
        ):
            return 0
        return _travel_cost(_head_anchor, s.item, travel_minutes)

    # ---- ① 锚点：transfers（±90 缓冲）+ 完全钉死项 ----
    occupied: list[tuple[int, int, object]] = []
    # 落地侧首停地板（同 _after_transfer_buffer 口径）：非餐/非酒店候选
    # 起点不得落 [te+90, te+150)——基础占用块已拦 <te+90 的重叠。
    arrival_floor_zones: list[tuple[int, int]] = []
    city_windows: list[tuple[TransferItem, int, int]] = []
    for item in transfers:
        window = _fixed_transfer_window(item)
        if window is None:
            return None
        ts, tdur = window
        city_windows.append((item, ts, ts + tdur))
        occupied.append(
            (ts - INTERCITY_BUFFER_MINUTES, ts + tdur + INTERCITY_BUFFER_MINUTES, item)
        )
        if item.mode in ("train", "flight"):
            arrival_floor_zones.append(
                (
                    ts + tdur + INTERCITY_BUFFER_MINUTES,
                    ts + tdur + ARRIVAL_STOP_FLOOR_MINUTES,
                )
            )
    rest: list[_VisitSpec] = []
    for spec in specs:
        flexed = flex_day and spec.dur_lo and spec.dur_lo < spec.dur
        soft_meal = spec.item.soft_pin and (spec.item.category or "") == "food"
        if spec.lo == spec.hi and not spec.windows and not flexed and not soft_meal:
            occupied.append((spec.lo, spec.lo + spec.dur, spec.item))
        else:
            rest.append(spec)
    if travel_minutes is not None:
        # 钉点直落不验腿（铁律 19：用户钉不可弹），但零/短间隔须留痕——
        # 2026-11-13 秦俑情 11:00 散场→41km 外餐厅 12:20 案：生成端任何
        # 漏网组合至少进日志，不得静默（用户拍板：所有 OBJECT 计腿）。
        _pin_occ = [o for o in occupied if isinstance(o[2], VisitItem)]
        for ps_, pe_, pitem in _pin_occ:
            for os_, oe_, oitem in _pin_occ:
                if oitem is pitem:
                    continue
                if oe_ <= ps_ and ps_ - oe_ < _travel_cost(
                    oitem, pitem, travel_minutes
                ):
                    logger.warning(
                        "solver: pinned %s day %s starts %d min after %s "
                        "ends — leg is %d min (under-counted travel)",
                        pitem.name,
                        day.day,
                        ps_ - oe_,
                        oitem.name,
                        _travel_cost(oitem, pitem, travel_minutes),
                    )
                if os_ >= pe_ and os_ - pe_ < _travel_cost(
                    pitem, oitem, travel_minutes
                ):
                    logger.warning(
                        "solver: %s day %s starts %d min after pinned %s "
                        "ends — leg is %d min (under-counted travel)",
                        oitem.name,
                        day.day,
                        os_ - pe_,
                        pitem.name,
                        _travel_cost(pitem, oitem, travel_minutes),
                    )
    # 酒店卡固定占用窗（2026-11-14：夜卡吃 21:00 闸但不判死整日）
    for h in hotels:
        if h.start_time is None:
            continue
        hs = _to_minutes(h.start_time)
        he = (
            _to_minutes(h.end_time)
            if h.end_time is not None
            else hs + int(h.duration_minutes or 60)
        )
        if he > hs:
            occupied.append((hs, he, h))
    occupied.sort(key=lambda o: o[0])

    def _travel(a, b) -> int:
        if travel_minutes is None:
            return 0
        return _travel_cost(a, b, travel_minutes)

    def _morning_extra_cost(t: int, item: VisitItem) -> int:
        # 上午一个点（2026-11-03 拍板）：候选会构成第二个（及以后）晨点
        # 时计罚——已占晨点含用户钉（钉本身不动，后续自由点让位午后）。
        if t >= MORNING_ONE_SITE_END_MINUTES or not _is_morning_site(item):
            return 0
        for os_, _oe, oitem in occupied:
            if (
                isinstance(oitem, VisitItem)
                and os_ < MORNING_ONE_SITE_END_MINUTES
                and _is_morning_site(oitem)
            ):
                return MORNING_ONE_SITE_PENALTY
        return 0

    def _show_early_cost(t: int, item: VisitItem) -> int:
        # 演出场次偏好（2026-11-03 拍板「演出优先傍晚/晚场」）：带真场次
        # 的演出早于 15:00 开场计罚——晚场可行时不占上午（上午名额留给
        # 观光点）；量纲同上午超点罚，压过单次插入走行差。pinned 演出走
        # 锚点通道不进本函数（铁律 19）。无场次演出按正常景点排（
        # 2026-11-06 拍板），不吃晚场偏好罚——与 CP 路径 show_early_lits
        # 的场次闸同口径。
        if t >= SHOW_LATE_SESSION_MINUTES or not _is_show(item):
            return 0
        if not show_session_starts(item.opening_hours):
            return 0
        return SHOW_EARLY_SESSION_PENALTY

    def _cw_afternoon_cost(t: int, item: VisitItem) -> int:
        # CITYWALK 下午场（2026-11-06 二拍）：普通街区 <13:00、街区型
        # 演出块 <16:00 开场计罚——量纲同早场罚，压过单次插入走行差。
        # pinned 有时刻走锚点通道不进本判定（铁律 19，判定内已豁免）。
        if item.pinned and item.start_time is not None:
            return 0
        if _is_theme_block(item):
            return (
                CITYWALK_AFTERNOON_PENALTY if t < THEME_BLOCK_AFTERNOON_MINUTES else 0
            )
        if _is_citywalk(item):
            return CITYWALK_AFTERNOON_PENALTY if t < CITYWALK_AFTERNOON_MINUTES else 0
        return 0

    def _remote_late_cost(t: int, item: VisitItem) -> int:
        # 远郊件上午开场（2026-11-15 拍板）：12:00 后开场计罚——量纲同其它
        # 时段偏好，压过单次插入走行差；pinned 有时刻走锚点通道（铁律 19）。
        if t < REMOTE_AFTERNOON_MINUTES or not _is_remote_visit(item):
            return 0
        return REMOTE_AFTERNOON_PENALTY

    def _afternoon_big_cost(t: int, item: VisitItem) -> int:
        # 下午单大点（2026-11-04 拍板）：候选会是当日第二个 ≥13:00 开场
        # 大点时计罚——豁免面与「上午一个点」一致（用户自钉有时刻不计，
        # 双钉合法且不挤占后续自由点）。罚 >> 单次插入走行差。贴邻豁免
        # （2026-11-08 城心簇拆天案）：与已排下午大点在近距同日圈
        # （NEAR_SAMEDAY_KM）内=同片区连游不计罚（与 plan 兜底层同口径）。
        if t < AFTERNOON_START_MINUTES or not _is_big_site(item):
            return 0
        for os_, _oe, oitem in occupied:
            if (
                isinstance(oitem, VisitItem)
                and oitem is not item
                and os_ >= AFTERNOON_START_MINUTES
                and _is_big_site(oitem)
                and not (
                    item.location is not None
                    and oitem.location is not None
                    and _haversine_km(item.location, oitem.location) <= NEAR_SAMEDAY_KM
                )
            ):
                return AFTERNOON_ONE_BIG_PENALTY
        return 0

    def _big_first_cost(t: int, item: VisitItem) -> int:
        # 大点先排（2026-11-04 拍板「先排大点，再排轻点」）：候选
        # 大点落在轻点之后、或候选轻点插到大点之前，均计罚——双向对称，
        # 任一插入次序造出的同对逆序同价；大点互排/轻点互排不算。
        big = _is_big_site(item)
        light = _is_light_sight(item)
        if not big and not light:
            return 0
        cost = 0
        for os_, _oe, oitem in occupied:
            if not isinstance(oitem, VisitItem):
                continue
            if big and _is_light_sight(oitem) and os_ < t:
                cost += BIG_FIRST_PENALTY
            elif light and _is_big_site(oitem) and os_ > t:
                cost += BIG_FIRST_PENALTY
        return cost

    def _head_first_cost(t: int, item: VisitItem) -> int:
        # 头档距离规则（2026-11-05 拍板）：非候选插到候选前、或候选插到
        # P（最优先候选）前，均计罚——双向对称，量纲同大点先排。插入序
        # 已让候选先插（_hkey），本罚守打磨/回填不逆序。
        if _head_p is None:
            return 0
        cost = 0
        for os_, _oe, oitem in occupied:
            if not isinstance(oitem, VisitItem):
                continue
            if (oitem.category or "") in ("food", "hotel"):
                continue
            if _is_head_candidate(oitem):
                if not _is_head_candidate(item) and os_ > t:
                    cost += HEAD_FIRST_PENALTY
                elif (
                    _is_head_candidate(item)
                    and item is not _head_p
                    and oitem is _head_p
                    and os_ > t
                ):
                    cost += HEAD_FIRST_PENALTY
        return cost

    # 软钉餐机动跨度（非餐条目的条件块）：餐可在 [P-30, P+30] 开餐、
    # 时长 [dur-30, dur]——其它条目要么在 P+30 前收尾（餐顺延接后），
    # 要么从 P+dur-60（最早缩餐终点）后开始。2026-11-01 ±30 规则。
    # 2026-11-11 扩口径：覆盖全部软钉餐（含只滑窗不缩时的晚餐）——
    # 软钉餐让位排到大点之后，大点须给餐留机动跨度；否则晚餐先占死
    # 窗、大点唯一可行档被堵。
    flex_pins: list[tuple[int, int]] = []
    for spec in rest:
        if (
            flex_day
            and spec.item.soft_pin
            and (spec.item.category or "") == "food"
            and spec.item.start_time is not None
        ):
            flex_pins.append((_to_minutes(spec.item.start_time), spec.dur))

    def _fits(t: int, dur: int, spec: _VisitSpec) -> bool:
        e = t + dur
        if e > day_end:
            return False
        cap = generic_entry_cap(spec.item, hours.get(spec.item.poi_id))
        if cap is not None and t > cap:
            return False
        is_flex_meal = spec.dur_lo and spec.dur_lo < spec.dur
        if (spec.item.category or "") not in ("food", "hotel"):
            for fs, fe in arrival_floor_zones:
                if fs <= t < fe:
                    return False
        for tr, ts_, te_ in city_windows:
            # 转场城市侧闸（2026-11-02）：到达城条目不得排在落地前
            # （含发车前的上午空窗）；出发城条目不得排在离城之后。
            side = _city_side(spec.item, tr)
            if side == "after" and t < te_:
                return False
            if side == "before":
                if e > ts_:
                    return False
                # 离城日上午闸（2026-11-03 拍板）：火车/大巴/飞机
                # ≥12:00 发车时出发城条目一律上午收尾，<12:00 发车
                # 整日无安排——与 CP 路/plan 兜底同口径。
                mcap = _leaving_morning_cap(tr.mode, ts_)
                if mcap is not None and e > mcap:
                    return False
        if not is_flex_meal:
            for pin, mdur in flex_pins:
                span_lo, span_hi = (
                    pin - _MEAL_FLEX_SLIDE_MINUTES,
                    (pin + _MEAL_FLEX_SLIDE_MINUTES + mdur),
                )
                if t < span_hi and e > span_lo:
                    if e <= pin + _MEAL_FLEX_SLIDE_MINUTES:
                        continue  # 餐顺延接后：合法
                    if t >= pin + mdur - 60:
                        continue  # 餐提前+缩短后开始：合法
                    return False
        for os_, oe_, oitem in occupied:
            if t < oe_ and e > os_:
                # 同址餐饮融合豁免（2026-11-12 拍板「街区天然有餐饮...街区
                # 的时间里包含了餐厅时间」）：food 卡完整嵌进同址宿主卡窗
                # 不判双订；部分溢出/非同址照旧拦。
                if isinstance(oitem, VisitItem) and fusion_food_nested(
                    spec.item, oitem, (t, e), (os_, oe_)
                ):
                    continue
                return False
            if isinstance(oitem, VisitItem) and travel_minutes is not None:
                if e <= os_ and os_ - e < _travel(spec.item, oitem):
                    return False
                if t >= oe_ and t - oe_ < _travel(oitem, spec.item):
                    return False
        return True

    def _fusion_host_span(t: int, dur: int, item: VisitItem) -> bool:
        # food 卡 [t,t+dur] 完整落进同址宿主已排窗=嵌套融合（2026-11-12
        # 拍板）：骑宿主腿——不新增走行，且强偏好于独立餐位。豁免口径
        # （声明场次餐）统一走 fusion_food_nested 唯一定义点。
        return (item.category or "") == "food" and any(
            isinstance(oitem, VisitItem)
            and fusion_food_nested(item, oitem, (t, t + dur), (os_, oe_))
            for os_, oe_, oitem in occupied
        )

    def _added_travel(t: int, dur: int, item: VisitItem) -> int:
        # 换乘锚不参与走行记账（PR2 起矩阵+换乘日在此 AttributeError 必崩
        # →整日静默降级；与 _fits 的 isinstance 守卫同口径，2026-11-01 修）
        if _fusion_host_span(t, dur, item):
            return 0  # 同址嵌套餐骑宿主腿，不新增走行
        before = [o for o in occupied if o[1] <= t]
        after = [o for o in occupied if o[0] >= t + dur]
        added = 0
        if before and isinstance(before[-1][2], VisitItem):
            added += _travel(before[-1][2], item)
        if after and isinstance(after[0][2], VisitItem):
            added += _travel(item, after[0][2])
        return added

    def _try_insert(spec: _VisitSpec) -> int | None:
        """最廉插入：返回落位起点；软钉餐分层（全时长→±30 域→缩 30）。"""
        flexed = flex_day and spec.dur_lo and spec.dur_lo < spec.dur
        pin = (
            _to_minutes(spec.item.start_time)
            if spec.item.start_time is not None
            else None
        )
        durs = [spec.dur] + ([spec.dur_lo] if flexed else [])
        best: tuple[int, int, int] | None = None  # (added, t, dur)
        for dur in durs:
            for lo, hi in _candidate_starts(spec):
                if flexed and pin is not None:
                    lo_d = max(lo, pin - _MEAL_FLEX_SLIDE_MINUTES)
                    hi_d = min(hi, pin + _MEAL_FLEX_SLIDE_MINUTES)
                    starts = sorted(set(list(range(lo_d, hi_d + 1, 15)) + [pin]))
                else:
                    starts = list(range(lo, hi + 1))
                for t in starts:
                    if not _fits(t, dur, spec):
                        continue
                    key = (
                        _added_travel(t, dur, spec.item)
                        + _morning_extra_cost(t, spec.item)
                        + _show_early_cost(t, spec.item)
                        + _afternoon_big_cost(t, spec.item)
                        + _big_first_cost(t, spec.item)
                        + _head_first_cost(t, spec.item)
                        + _cw_afternoon_cost(t, spec.item)
                        + _remote_late_cost(t, spec.item)
                        + (
                            -FUSION_NEST_BONUS
                            if _fusion_host_span(t, dur, spec.item)
                            else 0
                        ),
                        t,
                    )
                    if best is None or key < (best[0], best[1]):
                        best = (key[0], t, dur)
            if best is not None and not flexed:
                break  # 常规条目首个时长命中即定（都同一 dur）
        if best is None:
            return None
        _, t, dur = best
        occupied.append((t, t + dur, spec.item))
        occupied.sort(key=lambda o: o[0])
        return t if dur == spec.dur else -(t + 1)  # 负数标记=缩时长落位

    # ---- ①b 夜档贴排组合锚定（2026-11-07 拍板「两卡贴排，作为一个
    # SITE 排列组合」）：夜档点按 16:00 后开场倾向先落位，普通点紧贴其
    # 开场前收尾（隔走行分钟，与 CP 弧约束同语义）；16:00 后无档退全域
    # 最早可行档（贴排优先于夜档倾向）；任一侧装不下即组合解绑留痕，
    # 两卡回普通插入各自落位。锚定组合不进 ② 插入序、不进 ③ 打磨。
    combo_anchored: set[str] = set()

    def _first_feasible(sp: _VisitSpec, floor: int | None) -> int | None:
        domains = [d for d in _candidate_starts(sp)]
        if floor is not None:
            floored = [(max(lo, floor), hi) for lo, hi in domains if hi >= floor]
            if floored:
                domains = floored
        for lo, hi in domains:
            for t in range(lo, hi + 1):
                if _fits(t, sp.dur, sp):
                    return t
        return None

    for a_idx, n_idx in _night_combo_pairs(specs):
        sp_a, sp_n = specs[a_idx], specs[n_idx]
        n_start = _first_feasible(sp_n, THEME_BLOCK_AFTERNOON_MINUTES)
        if n_start is None:
            n_start = _first_feasible(sp_n, None)
        if n_start is None:
            logger.info("plan: night-combo skip %s no feasible slot", sp_n.item.name)
            continue
        gap_min = _travel(sp_a.item, sp_n.item) if travel_minutes is not None else 0
        a_start = n_start - gap_min - sp_a.dur
        if a_start < sp_a.lo or not _fits(a_start, sp_a.dur, sp_a):
            logger.info(
                "plan: night-combo unbound %s+%s no contiguous slot",
                sp_a.item.name,
                sp_n.item.name,
            )
            continue
        occupied.append((a_start, a_start + sp_a.dur, sp_a.item))
        occupied.append((n_start, n_start + sp_n.dur, sp_n.item))
        occupied.sort(key=lambda o: o[0])
        combo_anchored.update((sp_a.item.item_id, sp_n.item.item_id))
        rest = [s for s in rest if s is not sp_a and s is not sp_n]
        logger.info(
            "plan: night-combo anchored %s %s-%s -> %s %s-%s",
            sp_a.item.name,
            _to_time(a_start),
            _to_time(a_start + sp_a.dur),
            sp_n.item.name,
            _to_time(n_start),
            _to_time(n_start + sp_n.dur),
        )

    # ---- ② 大点先插（难放优先），软钉餐最后（可让位） ----
    # 插入序叠加头档距离规则（2026-11-05）：候选组最先、组内距酒店锚
    # 降序（远的占上午头档），其后维持时长降序原口径。
    # 2026-11-11 拍板序修正：钉住件（含钉住餐）最先落（刚性锚点）；
    # flex 日未钉软钉餐排最后（可让位——先占死餐窗会堵死大点唯一
    # 可行档）；非 flex 日软钉餐是刚性锚点，维持食序优先原口径。
    # 食序优先=插在普通参访之前（非 flex 日软钉餐排程域已锚定
    # lo=hi=pin，先落保住系统摆的餐窗；曾与参访同档竞争，参访先插
    # 会抢走软钉餐唯一可行档致占位件被 dropped/真餐卡变未排——
    # 2026-11-13 无 food 日午餐占位丢失案根修）。
    def _hkey(s: _VisitSpec) -> tuple:
        soft_food = (
            not s.item.pinned and s.item.soft_pin and (s.item.category or "") == "food"
        )
        soft_food_yieldable = flex_day and soft_food
        # 约束紧者先钉（2026-11-14 用户拍板「按重要度和约束强者钉住时间
        # ——show time / best visit time / open hours etc.，然后排相邻
        # 景点」）：最晚可行起点 s.hi 越早=窗口越紧，越先占位——否则
        # 3h 的慕田峪先插把 2h 的故宫（最晚入场 15:30）挤出可行域。
        return (
            0
            if s.item.pinned
            else (3 if soft_food_yieldable else (1 if soft_food else 2)),
            s.hi,
            0 if (_head_p is not None and _is_head_candidate(s.item)) else 1,
            -_head_dist(s),
            -s.dur,
        )

    dur_overrides: dict[str, int] = {}
    unsched_meals: list[VisitItem] = []

    # ---- ②a 晚宴就近并块（2026-11-10 拍板「餐卡可推迟/并景点卡」兑现）：
    # 晚餐软钉餐落不进餐窗、但与当日 ≥16:00 收尾的近距（≤NEAR_SAMEDAY_
    # KM）参访块同址时不丢餐——直接粘接在该块尾部（晚宴就在该场馆
    # 内/旁），先于「窗满丢餐」降级触发。结构化锚定（入 combo_anchored）
    # 不参与 ③ 打磨挪洞。午餐不并块（pin <16:00 一律不走此通道）。
    def _glue_evening_mate(spec: _VisitSpec) -> bool:
        item = spec.item
        if (item.category or "") != "food":
            return False
        if item.location is None or item.start_time is None:
            logger.info(
                "solver: dinner glue declined day %s %s (no location/pin)",
                day.day,
                item.name,
            )
            return False
        if _to_minutes(item.start_time) < 16 * 60:
            return False
        mates = [
            (oe_, oitem)
            for _os_, oe_, oitem in occupied
            if isinstance(oitem, VisitItem)
            and (oitem.category or "") != "food"
            and oitem.location is not None
            and oe_ >= 16 * 60
            and _haversine_km(item.location, oitem.location) <= NEAR_SAMEDAY_KM
        ]
        if not mates:
            logger.info(
                "solver: dinner glue declined day %s %s (no evening mate "
                "within %.0fkm)",
                day.day,
                item.name,
                NEAR_SAMEDAY_KM,
            )
            return False
        mates.sort(key=lambda m: (_haversine_km(item.location, m[1].location), m[0]))
        durs = [spec.dur] + (
            [spec.dur_lo] if flex_day and spec.dur_lo and spec.dur_lo < spec.dur else []
        )
        for dur in durs:
            for oe_, oitem in mates:
                # 与 ①b 贴排组合同口径：块间接走行分钟（同址矩阵值≈0），
                # 不零间隙硬贴（矩阵闸 _fits 1494 行会弹回）。
                t = oe_ + _travel(oitem, item)
                if t + dur > day_end or not _fits(t, dur, spec):
                    continue
                occupied.append((t, t + dur, item))
                occupied.sort(key=lambda o: o[0])
                combo_anchored.add(item.item_id)
                if dur != spec.dur:
                    dur_overrides[item.item_id] = dur
                logger.info(
                    "solver: dinner glued after evening mate day %s %s -> "
                    "%s-%s (%.1fkm %s)",
                    day.day,
                    item.name,
                    _to_time(t),
                    _to_time(t + dur),
                    _haversine_km(item.location, oitem.location),
                    oitem.name,
                )
                return True
        logger.info(
            "solver: dinner glue declined day %s %s (mates exist but no fit)",
            day.day,
            item.name,
        )
        return False

    hard = [s for s in rest if not (flex_day and s.dur_lo and s.dur_lo < s.dur)]
    meals = [s for s in rest if s not in hard]
    for spec in sorted(hard, key=_hkey):
        marker = _try_insert(spec)
        if marker is None and (
            spec.item.soft_pin and (spec.item.category or "") == "food"
        ):
            if _glue_evening_mate(spec):
                continue
            logger.info(
                "solver: meal slot infeasible day %s %s -> keep unscheduled",
                day.day,
                spec.item.name,
            )
            unsched_meals.append(spec.item)
            continue
        if marker is None:
            return None
        if marker < 0:
            dur_overrides[spec.item.item_id] = spec.dur_lo
    for spec in meals:
        marker = _try_insert(spec)
        if marker is None:
            if _glue_evening_mate(spec):
                continue
            # 餐卡降级不连坐（2026-11-08 远郊组合案根修）：晚饭开餐窗被晚场
            # 演出整窗占死（远郊演出 17:00-18:20 vs [17:00,18:00)）时，整
            # 日四件参访好解被一张餐卡作废→回落 CP/兜底→扫尾把组合件
            # 挪散。餐卡按「窗满丢餐/自由安排占位」口径降级为不排时刻
            # 占位（交调用方兜底排序），参访解保住。
            logger.info(
                "solver: meal slot infeasible day %s %s -> keep unscheduled",
                day.day,
                spec.item.name,
            )
            unsched_meals.append(spec.item)
            continue
        if marker < 0:
            entry = next(o for o in occupied if o[2] is spec.item)
            dur_overrides[spec.item.item_id] = entry[1] - entry[0]
        if marker < 0:
            entry = next(o for o in occupied if o[2] is spec.item)
            dur_overrides[spec.item.item_id] = entry[1] - entry[0]

    # ---- ③ 重定位打磨：单点挪洞降总走行（一轮，仅 matrix 模式） ----
    if travel_minutes is not None and len(occupied) > 2:

        def _total_travel() -> int:
            # occupied 已按 start 有序——直接取参访子列；上午一个点罚
            # （2026-11-03 拍板）计入总成本：打磨挪点不得靠双晨点省走行。
            # 下午单大点/大点先排（2026-11-04 拍板）同口径入账。
            ordered = [o[2] for o in occupied if isinstance(o[2], VisitItem)]
            travel = sum(
                _travel(ordered[i], ordered[i + 1]) for i in range(len(ordered) - 1)
            )
            mornings = sum(
                1
                for o in occupied
                if isinstance(o[2], VisitItem)
                and o[0] < MORNING_ONE_SITE_END_MINUTES
                and _is_morning_site(o[2])
            )
            # 贴邻豁免（2026-11-08 城心簇拆天案）：近距同日圈内成对
            # 下午大点不计超点——打磨挪点不得靠拆贴邻对省罚。
            _aft_entries = [
                o[2]
                for o in occupied
                if isinstance(o[2], VisitItem)
                and o[0] >= AFTERNOON_START_MINUTES
                and _is_big_site(o[2])
            ]
            _aft_ex = _adjacent_big_ids(_aft_entries)
            aft_bigs = sum(1 for x in _aft_entries if id(x) not in _aft_ex)
            inversions = sum(
                1
                for ob in occupied
                if isinstance(ob[2], VisitItem) and _is_big_site(ob[2])
                for ol in occupied
                if isinstance(ol[2], VisitItem)
                and ol[2] is not ob[2]
                and _is_light_sight(ol[2])
                and ob[0] > ol[0]
            )
            # 头档距离规则（2026-11-05 拍板）同口径入账：打磨挪点不得靠
            # 候选逆序省走行（非候选占候选前、候选占 P 前）。
            head_viol = 0
            if _head_p is not None:
                seq_h = [
                    o[2]
                    for o in occupied
                    if isinstance(o[2], VisitItem)
                    and (o[2].category or "") not in ("food", "hotel")
                ]
                for x in range(len(seq_h)):
                    for y in range(x + 1, len(seq_h)):
                        a, b = seq_h[x], seq_h[y]
                        if (not _is_head_candidate(a) and _is_head_candidate(b)) or (
                            b is _head_p and a is not _head_p and _is_head_candidate(a)
                        ):
                            head_viol += 1
            remote_late = sum(
                1
                for o in occupied
                if isinstance(o[2], VisitItem)
                and o[0] >= REMOTE_AFTERNOON_MINUTES
                and _is_remote_visit(o[2])
            )
            return (
                travel
                + max(0, mornings - 1) * MORNING_ONE_SITE_PENALTY
                + remote_late * REMOTE_AFTERNOON_PENALTY
                + max(0, aft_bigs - 1) * AFTERNOON_ONE_BIG_PENALTY
                + inversions * BIG_FIRST_PENALTY
                + head_viol * HEAD_FIRST_PENALTY
            )

        base = _total_travel()
        for spec in specs:
            if spec.item.item_id in combo_anchored:
                continue  # 夜档贴排组合（①b）：贴排结构不参与打磨挪洞
            entry = next((o for o in occupied if o[2] is spec.item), None)
            if entry is None or spec.lo == spec.hi:
                continue
            dur = entry[1] - entry[0]
            occupied.remove(entry)
            best = None
            for lo, hi in _candidate_starts(spec):
                for t in range(lo, hi + 1):
                    if _fits(t, dur, spec):
                        added = (
                            _added_travel(t, dur, spec.item)
                            + _morning_extra_cost(t, spec.item)
                            + _afternoon_big_cost(t, spec.item)
                            + _big_first_cost(t, spec.item)
                            + _head_first_cost(t, spec.item)
                        )
                        if best is None or added < best[0]:
                            best = (added, t)
            if best is None:
                occupied.append(entry)  # 理论不可达（刚移出时可行）
                occupied.sort(key=lambda o: o[0])
                continue
            _, t = best
            occupied.append((t, t + dur, spec.item))
            occupied.sort(key=lambda o: o[0])
            if _total_travel() >= base:
                occupied.remove(next(o for o in occupied if o[2] is spec.item))
                occupied.append(entry)
                occupied.sort(key=lambda o: o[0])

    # ---- 输出 ----
    placed: list[tuple[int, object]] = []
    seen_transfers: set[str] = set()
    for os_, oe_, oitem in occupied:
        if isinstance(oitem, VisitItem) and (oitem.category or "") == "hotel":
            continue  # 酒店卡在下方一次性回归（防重复卡）
        if isinstance(oitem, TransferItem):
            ts = os_ + INTERCITY_BUFFER_MINUTES
            placed.append((ts, oitem))
            seen_transfers.add(oitem.item_id)
        else:
            dur = dur_overrides.get(oitem.item_id, oe_ - os_)
            update: dict[str, object] = {
                "start_time": _to_time(os_),
                "end_time": _to_time(os_ + dur),
            }
            if dur != (oitem.duration_minutes or dur):
                update["duration_minutes"] = dur  # 软钉缩餐同步条目时长
            placed.append((os_, oitem.model_copy(update=update)))
    for item in transfers:
        if item.item_id not in seen_transfers:
            placed.append((_to_minutes(item.start_time), item))
    # 酒店卡原样回归输出（不参与排程，只作固定窗）
    for h in hotels:
        placed.append(
            (
                _to_minutes(h.start_time) if h.start_time is not None else 24 * 60 + 1,
                h,
            )
        )
    placed.sort(key=lambda pair: (pair[0], getattr(pair[1], "item_id", "")))
    for m in unsched_meals:
        if is_lunch_placeholder(m) or is_dinner_placeholder(m):
            logger.info(
                "solver: meal placeholder dropped day %s %s",
                day.day,
                m.item_id,
            )
            continue
        placed.append(
            (24 * 60, m.model_copy(update={"start_time": None, "end_time": None}))
        )
    return DayPlan(day=day.day, base_city=day.base_city, items=[i for _, i in placed])


def solve_plan(
    plan: ItineraryPlan,
    *,
    poi_hours: list[PoiHours],
    travel_minutes: dict[tuple[str, str], int] | None = None,
    time_budget_seconds: float = 3.0,
    meal_flex: bool = False,
    scheduler: str | None = None,
) -> ItineraryPlan | None:
    """Solve every day independently; a failing day keeps its input layout.

    2026-10-31 上午空排事故：旧「单日失败作废整单」让一个过约束日
    （晚场演出+返程航班缓冲）把其余各天的好解一起拖进顺序兜底，
    第 2/3 天上午全空。现在失败日原样保留（未排时间的条目由调用方
    的 _fallback_sequence_times 逐日收口），其余天保住 solver 优化解；
    调用方以「还有无 untimed 参访」判定是否降级披露。
    """
    solved_days: list[DayPlan] = []
    # PR2（2026-11-01 用户批《求解器升级建议》）：插入式排时为主路
    # （确定性、零塌方、O(n²)）；CHINATRIP_SCHEDULER=cp 回旧 CP 主路做
    # 基准对照；插入失败的日回落 CP solve_day，再失败保输入（按日降级）。
    # scheduler 显式参数优先（编辑路径传 "cp" 保与历史会话幂等），
    # 缺省 env：insertion=插入主路（生成），cp=旧 CP 主路（A/B 基准）。
    mode = scheduler or os.environ.get("CHINATRIP_SCHEDULER", "insertion")
    use_insertion = mode != "cp"
    for day in plan.days:
        solved = None
        if use_insertion:
            solved = insertion_schedule_day(
                day,
                poi_hours=poi_hours,
                travel_minutes=travel_minutes,
                meal_flex=meal_flex,
            )
        if solved is None:
            solved = solve_day(
                day,
                poi_hours=poi_hours,
                travel_minutes=travel_minutes,
                time_budget_seconds=time_budget_seconds,
                meal_flex=meal_flex,
            )
        solved_days.append(solved if solved is not None else day.model_copy(deep=True))
    return plan.model_copy(update={"days": solved_days})


#: §6.9 names the pipeline entrypoint ``solve_itinerary``; it is the
#: whole-plan solve.
solve_itinerary = solve_plan
