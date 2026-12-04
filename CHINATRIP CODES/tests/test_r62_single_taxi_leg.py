# -*- coding: utf-8 -*-
"""R62：远郊日去程「酒店 → 乘车点」打车段只呈现一次（2026-11-29）。

用户令「交通腿统一成一种形式」收尾：浏览器实测远郊日同一段打车显示三遍
（酒店晨卡接驳块的「打车」行 / 独立打车卡的统一腿行 / 去程班车卡接驳块的
「打车」行），分钟数还各不相同。定版：
  * 打车段 = 独立打车卡的统一腿行（唯一出处）；
  * 班车链 = 去程班车卡（access-out-*）上的一块（唯一出处），晨卡不再重复；
  * 链内购票行在打车段已独立时只写接驳票价。
判据全是类级的：当日是否存在指向同一站点的 taxi-board-* / access-out-* 卡。

静态接线断言 + 抽真源码求值（两个判别式从 index.html 原文抽出、喂夹具）。
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"


def _html() -> str:
    return (STATIC / "index.html").read_text(encoding="utf-8")


def test_chain_block_yields_to_outbound_card_and_taxi_row():
    html = _html()
    # 链块闸：既有字面量保留（R56 守门），前面加「去程卡已带链则让位」
    assert "if (hasKm || isSynth) {" in html
    gate = (
        "if (!chainOnOutboundCard && !retMoved && legD "
        "&& legD.service_name !== undefined "
        '&& (legD.mode === "access" || legD.taxi_km != null)) {'
    )
    assert gate in html
    # 判据=当日是否存在指向同一站点的打车卡/去程卡（不嗅探文案）
    assert "const taxiRowOwn = (function () {" in html
    assert '=== "taxi-board-" + siteId' in html
    assert 'iid.indexOf("access-out-") === 0' in html
    assert 'String((x && x.item_id) || "").indexOf("access-out-") === 0' in html
    assert "xd.next_item_id === legD.next_item_id" in html
    assert "/打车|乘车/" not in html.split("const taxiRowOwn")[1].split("})();")[0]


def test_taxi_line_and_pay_line_yield_inside_chain_blocks():
    html = _html()
    # 去程「打车 X km → 乘车点」两处出口都让位；回城尾段打车行不动（R39 守门）
    assert "if (!isRet && !taxiRowOwn && (Number(legD.taxi_km) || 0) > 0.05) {" in html
    assert "!taxiRowOwn && (Number(o.taxi_km) || 0) > 0.05 && o.boarding_stop" in html
    assert "if (!isRet && (Number(legD.taxi_km) || 0) > 0.05) {" not in html
    assert "if (isRet && !hasKm && (Number(legD.taxi_km) || 0) > 0.05) {" in html
    # 购票行：打车份已独立时只写接驳票价
    assert html.count('I18N.tf("card.hop.costShuttle", "接驳约 ¥{b}")') == 2
    assert "const oTaxi = taxiRowOwn ? 0 : (o.taxi_cost || 0);" in html
    assert (
        "const chainTaxi = (!isRet && taxiRowOwn) ? 0 : (legD.taxi_cost || 0);" in html
    )
    i18n = (STATIC / "i18n.js").read_text(encoding="utf-8")
    assert '"card.hop.costShuttle": "shuttle ~¥{b}",' in i18n


def test_predicates_evaluated_from_real_source():
    """抽 index.html 原文里的两个判别式求值（远郊日/legacy/异站点夹具）。"""
    html = _html()
    node = shutil.which("node")
    if node is None:
        import pytest

        pytest.skip("node not on PATH")
    m1 = re.search(r"const taxiRowOwn = \(function \(\) \{[\s\S]*?\}\)\(\);", html)
    m2 = re.search(
        r"const chainOnOutboundCard = [^\n]+\n[^\n]+\n[^\n]+\n\s*\}\);", html
    )
    assert m1 and m2, "判别式源码抽取失败"
    # 函数体不返回完成值（只有 eval 返回）——必须显式 return
    src = (
        m1.group(0)
        + "\n"
        + m2.group(0)
        + "\nreturn { taxiRowOwn, chainOnOutboundCard };"
    )
    script = """
const src = %s;
const ev = (it, legD, items, isSynth) =>
  new Function("it", "legD", "d", "isSynth", src)(it, legD, { items }, isSynth);
const morning = { item_id: "hotel-morning-d3" };
const out = {
  item_id: "access-out-v8",
  next_leg_detail: { mode: "access", service_name: "X", next_item_id: "v8" },
};
const taxi = { item_id: "taxi-board-v8" };
const chain = { mode: "access", service_name: "X", next_item_id: "v8", taxi_km: 0.98 };
const remote = [morning, taxi, out];
const r = [];
r.push(JSON.stringify(ev(morning, chain, remote, false)));
r.push(JSON.stringify(ev(out, out.next_leg_detail, remote, true)));
r.push(JSON.stringify(ev(morning, chain, [morning], false)));
const chain9 = { ...chain, next_item_id: "v9" };
r.push(JSON.stringify(ev(morning, chain9, [{ item_id: "taxi-board-v8" }, out], false)));
r.push(JSON.stringify(ev(morning, null, remote, false)));
console.log(r.join("|"));
""" % repr(src)
    out = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, encoding="utf-8"
    )
    assert out.returncode == 0, out.stderr[-400:]
    rows = [json.loads(x) for x in out.stdout.strip().split("|")]
    # 晨卡：去程卡已带同一站点的链 + 打车卡存在 → 整块让位、链内打车行让位
    assert rows[0] == {"taxiRowOwn": True, "chainOnOutboundCard": True}
    # 去程班车卡自己：照常渲染链块；打车行让位（打车卡存在）
    assert rows[1] == {"taxiRowOwn": True, "chainOnOutboundCard": False}
    # legacy：当天没有去程卡 → 晨卡照旧出链；没有打车卡 → 链内打车行照旧
    assert rows[2] == {"taxiRowOwn": False, "chainOnOutboundCard": False}
    # 打车卡指向别的站点（v8）而本链去 v9 → 互不影响
    assert rows[3] == {"taxiRowOwn": False, "chainOnOutboundCard": False}
    # 无明细的卡：两个判别式都不触发
    assert rows[4] == {"taxiRowOwn": False, "chainOnOutboundCard": False}


def test_sw_bumped_with_changelog():
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    m = re.search(r"const VERSION = 'v(\d+)'", sw)
    # 下限断言（并行会话可能继续 bump，R39 先例）
    assert m and int(m.group(1)) >= 179
    assert "// v179 2026-11-29:" in sw
    assert "R62" in sw and "card.hop.costShuttle" in sw
