# -*- coding: utf-8 -*-
"""R57：交通腿统一成一种形式 + 点击按方式分流高德（2026-11-29 用户令）。

用户原话（两种形式→一种）：
  1. 距下一站 XX 公里，车程约多少分钟，多少钱。点击转到高德。
  2. 乘车前往下一站。点击转到高德打车。
  两者其实是一个类型，需要统一成第一个形式。
  如果行走高德就跳到行走；如果是打车就跳到出租；
  如果是其它方式就跳转到公共交通。

落地：
  * taxi-board-* 打车卡带统一腿字段（legs.attach_outbound_taxi_cards），
    H5 卡名位用 legRowParts 渲染「↓ 距乘车点 X km · 车程约 N 分 · 约 ¥Y」；
  * 接驳/专线腿（next_leg_mode=access）腿行点击 → 高德公交路线（mode=bus）；
  * 桥卡整卡点击按 next_leg_mode 分流（walk/taxi/bus），不再嗅探卡名；
  * 桥卡分支补 preventDefault，卡内腿链接 href 不再原生二次打开。

静态接线断言（R41c/R49/R55 同款守门）。
"""

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"

BUS_URI = "&mode=bus&src=chinatrip&coordinate=gaode&callnative=1"
GATE = (
    "if (hasKm && !isBridgeCard && !isTaxiCard && !bridgeFollows && !trivialLeg(it)) {"
)
NEAR_BOARD = (
    'typeof it.distance_to_next_km === "number" '
    '&& it.distance_to_next_km <= 1.5 ? "walk" : "taxi"'
)
TRANSIT_TITLE = (
    'I18N.tf("card.transit.titlePre", "打开高德公交路线（起点=当前位置，终点=")'
)
EN_KEYS = (
    '"card.to_board": "↓ ",'
    '"card.km_board": " km to shuttle stop",'
    '"card.bridge.busTitle": "Tap to open Amap transit directions '
    '(origin = current location, destination = ",'
    '"card.transit.titlePre": "Open transit directions in AMap '
    '(start = current location, end = ",'
)


def _index():
    return (STATIC / "index.html").read_text(encoding="utf-8")


def test_transit_uri_builder_and_dispatch():
    html = _index()
    m = re.search(r"function amapTransitUrl\(to\) \{[\s\S]*?\n\}", html)
    assert m, "amapTransitUrl 函数缺失"
    body = m.group(0)
    assert BUS_URI in body, "公交 URI 模板缺失"
    assert "from=" not in body, "公交 URI 不得带 from=（起点=当前位置）"
    assert "I18N.pick(to" in body, "终点名未走 I18N（EN 场景出不了英文名）"


def test_bridge_card_dispatch_by_next_leg_mode_not_name():
    html = _index()
    # 方式判定只吃 next_leg_mode 字段，卡名嗅探（bTaxi 正则）必须绝迹
    assert "bTaxi" not in html, "桥卡方式仍按卡名嗅探（旧卡名正则残留）"
    assert 'String(it.next_leg_mode || "") === "taxi"' in html
    assert 'String(it.next_leg_mode || "") === "access" ? "bus" : "walk"' in html
    # 打车卡近距（乘车点 ≤1.5km）沿用步行口径
    assert NEAR_BOARD in html
    # 打车卡终点=乘车点（taxi_to），旧快照缺字段回落卡名不挂导航
    assert "function taxiBoardDest(it) {" in html
    assert "it.next_leg_detail && it.next_leg_detail.taxi_to" in html
    # 形状契约：带 location（legRowParts 的 dest 参数与 legPoint 都读 dest.location）
    assert "location: { lon: t.lon, lat: t.lat }" in html
    assert "if (isBoard && !(dest && dest.location" in html


def test_delegation_bus_branch_and_prevent_default():
    html = _index()
    i = html.index('data-bridge") === "taxi"')
    j = html.index('data-bridge") === "bus"')
    assert i < j, "委托分支顺序：taxi → bus → walk"
    assert BUS_URI in html[j : j + 400], "bus 分支缺公交 URI"
    # 整卡分支接管导航：preventDefault 在打开动作之前（卡内步行腿 href 不再双开）
    b = html.index("ev.preventDefault(); // R57")
    assert b < i, "preventDefault 必须先于 taxi/bus/walk 分支"


def test_taxi_board_row_and_footer_gate():
    html = _index()
    # 卡名位：桥卡与打车卡同一行构造（dest=乘车点），页脚闸排除打车卡（防双行）
    assert (
        "const brRow = (isBridgeCard || isTaxiCard) && !trivialLeg(it) ? "
        "legRowParts(it, d.items, idx, navDest) : null;" in html
    )
    assert "const navDest = isTaxiCard ? taxiBoardDest(it) : null;" in html
    # 同址占位桥卡（不出腿行）回落卡名——「同址 · 就在附近 / 自由活动」不被吞
    assert '(brRow || esc(I18N.pick(it, "name", "name_en"))) + "</span>" :' in html
    assert GATE in html
    # 打车卡腿行「距乘车点」措辞 + km 单位键（zh 内联默认，en 词典）
    assert 'I18N.tf("card.to_board", "↓ 距乘车点 ")' in html
    assert 'I18N.tf("card.km_board", " km")' in html
    # 接驳腿行 = 高德公交链接（无打车标记，走原生 href）
    assert TRANSIT_TITLE in html
    i18n = (STATIC / "i18n.js").read_text(encoding="utf-8")
    for key in EN_KEYS:
        assert key in i18n, "EN 词条缺失: " + key


def test_sw_bumped_with_changelog():
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    m = re.search(r"const VERSION = 'v(\d+)'", sw)
    # 下限断言（并行会话可能继续 bump，R39 先例）
    assert m and int(m.group(1)) >= 175
    assert "// v175 2026-11-29:" in sw
    assert "距乘车点" in sw and "mode=bus" in sw
