# -*- coding: utf-8 -*-
"""R55（2026-11-29 用户令）：车程腿行链接默认 TAXI——
1) 点击车程/接驳腿行 = 高德打车（复用桥卡 callTaxiTo：起点=当前位置、终点=下一站）；
2) href 兜底驾车 URL 不带 from=（官方 URI API：移动端 from 为空=当前位置）、
   callnative=1；
3) 悬停标题与终点名走 I18N（name_en 可用时出英文）；EN 词条同步改述打车。
静态接线断言（R41c/R49 同款守门）。"""

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"


def _index():
    return (STATIC / "index.html").read_text(encoding="utf-8")


def test_drive_href_fallback_current_location_start():
    html = _index()
    m = re.search(r"function navDriveUrl\(from, to\) \{[\s\S]*?\n\}", html)
    assert m, "navDriveUrl 函数缺失"
    body = m.group(0)
    amap = re.search(
        r'return "https://uri\.amap\.com/navigation\?[\s\S]*?callnative=1";', body
    )
    assert amap, "navDriveUrl 高德分支缺失"
    span = amap.group(0)
    assert "from=" not in span, "href 兜底仍带 from=（起点必须是当前位置）"
    assert "callnative=1" in span
    assert "&mode=car&src=chinatrip&coordinate=gaode" in span
    assert "I18N.pick(to" in body, "终点名未走 I18N（EN 场景出不了英文名）"
    assert "callnative=0" not in body, "旧网页版形态回潮"


def test_drive_row_click_intercepts_to_taxi_flow():
    html = _index()
    # 车程行锚点带打车标记与目的地数据；data-taxi 恰 2 处（模板 1 + 委托选择器 1）
    assert html.count("data-taxi") == 2
    assert 'data-taxi="1" data-name="' in html
    # 委托分支：拦截 → callTaxiTo（起点=当前位置，终点=下一站；复用桥卡打车全流程）
    assert re.search(
        r"closest\('a\.leg-link\[data-taxi\]'\)[\s\S]{0,500}?callTaxiTo\(llink", html
    ), "车程行打车委托分支缺失"
    assert re.search(r"data-taxi\]'\)[\s\S]{0,500}?preventDefault", html), (
        "委托分支缺 preventDefault"
    )
    # 委托分支先于桥卡整卡分支（防双触发）
    assert html.index("a.leg-link[data-taxi]") < html.index(
        'closest(".visit-block[data-bridge]")'
    )
    # 购票/官网/步行链接不受影响
    assert 'I18N.tf("card.hop.book", "购票/预约 →")' in html
    assert '"card.walkLink", "步行约 "' in html


def test_en_title_and_dest_name_english():
    html = _index()
    i18n = (STATIC / "i18n.js").read_text(encoding="utf-8")
    assert '"card.drive.titlePre", "打开高德打车（起点=当前位置，终点=")' in html
    assert "在地图打开驾车导航" not in html
    assert (
        '"card.drive.titlePre": "Open AMap taxi-hailing '
        '(start = your current location, end = ",' in i18n
    )
    assert "start = current site" not in i18n


def test_sw_bumped_with_changelog():
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    m = re.search(r"const VERSION = 'v(\d+)'", sw)
    assert m and int(m.group(1)) >= 172  # 下限断言（并行会话可能继续 bump，R39 先例）
    assert "// v172 2026-11-29:" in sw
    assert "callTaxiTo" in sw
