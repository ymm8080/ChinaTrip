# -*- coding: utf-8 -*-
"""R58 守门：站点名点击 → 高德导航起点=浏览器定位当前位置。

用户令（2026-11-29）「CLICK SITE WILL TURN TO AMAP, YET DEFAULT START POINT
SHOULD BE CURRENT ADDRESS. FIX」。接线断言（纯前端 index.html / i18n.js / sw.js）：
- openAmapNavTo 定义恰 1 次；site-link 委托分支改走该函数（mode=car，旧内联 window.open 零残留）；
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
        'openAmapNavTo(link.getAttribute("data-name") || "", slon, slat, "car")'
        in html
    )
    assert 'window.open("https://uri.amap.com/navigation?to=" + slon' not in html
    # 复用导航页既有纠偏函数（浏览器 WGS-84 → 高德 GCJ-02，源头一次转换）
    assert "const g = wgs2gcj(pos.coords.longitude, pos.coords.latitude);" in html


def test_from_query_and_safety_wiring():
    html = _html()
    # from= 拼装 + 改址走 location.replace（点击手势内已同步开窗，异步改址不被拦截器杀）
    assert 'win.location.replace(base + "&from=" + q)' in html
    # 起点=当前位置的名字走 i18n（zh 内联 fallback / en 词条）
    assert 'I18N.tf("card.nav.fromMe", "我的位置")' in html
    # 断 opener（等价 noopener 安全语义，同时保留窗口引用供改址）
    assert "win.opener = null;" in html
    # 定位不可用/被拒：保留不带 from 的原窗（finish("") 分支不 replace）
    assert "if (!q) return;" in html
    # geolocation timeout 之外的兜底超时闸
    assert 'timer = setTimeout(() => finish(""), 4000);' in html


def test_i18n_en_word():
    txt = (STATIC / "i18n.js").read_text(encoding="utf-8")
    assert '"card.nav.fromMe": "My location",' in txt


def test_sw_bumped_with_changelog():
    txt = (STATIC / "sw.js").read_text(encoding="utf-8")
    m = re.search(r"const VERSION = 'v(\d+)';", txt)
    assert m and int(m.group(1)) >= 176  # 下限守门：并行会话继续 bump 不误红
    assert "v176 2026-11-29" in txt
