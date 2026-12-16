# -*- coding: utf-8 -*-
"""R58 守门：站点名点击 → 高德导航起点=浏览器定位当前位置。

用户令（2026-11-29）「CLICK SITE WILL TURN TO AMAP, YET DEFAULT START POINT
SHOULD BE CURRENT ADDRESS. FIX」。接线断言（纯前端 index.html / i18n.js / sw.js）：
- openAmapNavTo 定义恰 1 次；site-link 委托分支改走该函数（mode=car，
  旧内联 window.open 零残留）；
- 函数内复用既有 wgs2gcj（浏览器 WGS-84 → 高德 GCJ-02）并拼 from= 改址、断 opener；
- 定位不可用/被拒/超时 = finish("") 保留原窗（移动端高德 from 空=自动定位兜底）；
- i18n en 词条 card.nav.fromMe；sw 版本 >= v176（下限守门，防并行抢号误红）。
"""

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"


def _html():
    return (STATIC / "index.html").read_text(encoding="utf-8")


def test_open_amap_nav_to_wiring():
    html = _html()
    assert html.count("function openAmapNavTo(name, lon, lat, mode) {") == 1
    # site-link 委托分支：有坐标站点点击改走 openAmapNavTo；旧内联 window.open 零残留
    assert (
        'openAmapNavTo(link.getAttribute("data-name") || "", slon, slat, "car")' in html
    )
    assert 'window.open("https://uri.amap.com/navigation?to=" + slon' not in html
    # 复用导航页既有纠偏函数（浏览器 WGS-84 → 高德 GCJ-02，源头一次转换）
    assert "const g = wgs2gcj(pos.coords.longitude, pos.coords.latitude);" in html


def test_from_query_and_safety_wiring():
    """起点=当前位置（R58 用户令）在「同页打开」（v187）口径下的接线。

    原断言钉的是「开新窗 + 异步定位后 win.location.replace 改址」那一版实现；
    v187 用户令改成同页打开（「后退」可回策划页），页面一跳走就等不到异步
    geolocation，于是改为同步取导航页已定位到的真坐标拼 from=。守门随之改判：
    ① 只有真定位已知才拼 from=（绝不拿兜底坐标冒充当前位置）；
    ② 起点名字走 i18n（zh 内联 fallback / en 词条）；
    ③ 同页打开：函数体内只 location.href，不开新窗、不做改址/opener 兜底。
    """
    html = _html()
    # from= 拼装：真定位（NAV.meReal / NAV.geolocOk）才带
    assert '"&from=" + me.lon + "," + me.lat + ","' in html
    assert "NAV.meReal && NAV.me && isFinite(NAV.me.lon)" in html
    assert "NAV.geolocOk && NAV.myPos && isFinite(NAV.myPos.lon)" in html
    # 起点=当前位置的名字走 i18n（zh 内联 fallback / en 词条）
    assert 'I18N.tf("card.nav.fromMe", "我的位置")' in html
    # 同页打开（用户「后退」回策划页）：函数体内只跳 location.href，不开新窗
    fn = html[
        html.index("function openAmapNavTo(") : html.index("function callTaxiTo(")
    ]
    assert "location.href = me" in fn
    assert "window.open(" not in fn


def test_i18n_en_word():
    txt = (STATIC / "i18n.js").read_text(encoding="utf-8")
    assert '"card.nav.fromMe": "My location",' in txt


def test_sw_bumped_with_changelog():
    txt = (STATIC / "sw.js").read_text(encoding="utf-8")
    m = re.search(r"const VERSION = 'v(\d+)';", txt)
    assert m and int(m.group(1)) >= 176  # 下限守门：并行会话继续 bump 不误红
    assert "v176 2026-11-29" in txt
