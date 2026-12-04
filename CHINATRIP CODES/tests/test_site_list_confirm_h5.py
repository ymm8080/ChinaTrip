"""景点清单确认卡的前端接线与行为（sites_source="plan"，2026-11-29 用户令
「应该在下面的 CONVERSATION 里互动得到 CONFIRMATION」）。

静态接线：开局两条发送路径带 confirm_sites、分支分流、词条、SW 版本；
真源码求值（node）：抽 index.html 原文里的 planSiteListCard / planConfirmSites，
用假 DOM 渲染并模拟点击，核对提交内容与回显（静态接线全绿不等于逻辑对）。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"
_SITES = ["外滩", "豫园", "故宫博物院", "天坛"]
_NEW_KEYS = (
    "plan.sites.notIncluded",
    "plan.sites.confirmPlan",
    "plan.sites.echoPlan",
    "plan.sites.echoDropped",
    "plan.sites.echoAdded",
    "plan.sites.applyingPlan",
)
_ALL_NAMES = [*_SITES, "上海博物馆", "八达岭长城"]
_BODY = {
    "state": "site_confirm",
    "sites_source": "plan",
    "sites": _SITES,
    "site_cities": {n: ("上海" if i < 2 else "北京") for i, n in enumerate(_SITES)}
    | {"上海博物馆": "上海", "八达岭长城": "北京"},
    "site_kinds": {n: "sight" for n in _ALL_NAMES},
    "site_names_en": {},
    "site_groups": [
        {"city": "上海", "sites": _SITES[:2], "alts": ["上海博物馆"]},
        {"city": "北京", "sites": _SITES[2:], "alts": ["八达岭长城"]},
    ],
    "reply": "先按你的天数排了一版行程",
}

_STUBS = r"""
const created = [];
const mk = () => ({ html: "", style: {}, children: [], onclick: null,
  textContent: "", appendChild(c) { this.children.push(c); return c; } });
const el = (html) => { const n = mk(); n.html = html; created.push(n); return n; };
const esc = (s) => String(s);
const I18N = { locale: () => "zh", city: (c) => c, tf: (key, zh) => zh };
const siteChipBoxes = [];
const planFormSyncFromPlan = () => {};
const busy = (_btn, fn) => fn();
const document = { getElementById: () => ({ scrollTop: 0 }) };
"""


def _html() -> str:
    return (STATIC / "index.html").read_text(encoding="utf-8")


def _i18n() -> str:
    return (STATIC / "i18n.js").read_text(encoding="utf-8")


def _sw() -> str:
    return (STATIC / "sw.js").read_text(encoding="utf-8")


def _en_dict(i18n: str) -> str:
    start = re.search(r'\n\s*"en": \{', i18n)
    assert start
    end = re.search(r'\n\s*"ja": \{', i18n[start.end() :])
    assert end
    return i18n[start.start() : start.end() + end.start()]


def _zh_dict(i18n: str) -> str:
    start = re.search(r'\n\s*"en": \{', i18n)
    assert start
    return i18n[: start.start()]


def _node(script: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    out = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, encoding="utf-8"
    )
    assert out.returncode == 0, out.stderr[-1200:]
    return out.stdout


# --- 静态接线 ---------------------------------------------------------------


def test_every_start_request_carries_the_confirm_sites_flag():
    html = _html()
    # 开局与差异确认卡选边后的重发：两条路径都带开关
    assert re.search(r"intake: undefined,\n\s*//[^\n]*\n\s*confirm_sites: true,", html)
    assert "payload.confirm_sites = true;" in html
    # 服务重启后的「按原参数重建并重发」不带开关：重建出来会是确认卡，
    # 用户那句话会被当成「回答卡片」吞掉
    assert 'api("/api/v1/plan/start", orig)' in html
    assert html.count('api("/api/v1/plan/start"') == 3


def test_site_confirm_branch_routes_plan_round_to_the_new_card():
    html = _html()
    head = 'if (body.state === "site_confirm" && (body.sites || []).length) {'
    assert head in html
    branch = html.index(head)
    routing = 'if (sitesSource === "plan" && Array.isArray(body.site_groups)) {'
    assert routing in html[branch : html.index("function planRenderSafe")]
    assert "planSiteListCard(holder, body);\n      return;" in html
    # 开新卡前先把上一张确认卡作废（与读点确认卡同款，R42）：连开两局时
    # 旧卡不得还能点（会打到新会话的确认接口上）
    assert re.search(
        r"closeSiteChipBoxes\(\);[^\n]*\n\s*planSiteListCard\(holder, body\);", html
    )
    # 三种读点轮（link/brief/image）的原分支关键行未动
    assert (
        'if (briefRound) { must.add(s); b.style.background = "#2563eb"; '
        'b.style.color = "#fff"; }' in html
    )
    assert 'I18N.tf("plan.chipConfirm","✅ 确认")' in html


def test_site_list_card_wiring_and_i18n_keys():
    html = _html()
    en = _en_dict(_i18n())
    assert "function planSiteListCard(holder, body) {" in html
    assert 'I18N.tf("plan.sites.notIncluded", "未纳入：")' in html
    assert 'I18N.tf("plan.sites.confirmPlan", "✅ 确认，按此规划")' in html
    assert "planConfirmSites(all, must, null, { planRound: true, kept: kept })" in html
    for key in _NEW_KEYS:
        assert f'I18N.tf("{key}"' in html, key
        assert f'"{key}": "' in en, key
    # 中文只走 tf 第二参，不进 zh 词典（仓库约定）
    zh = _zh_dict(_i18n())
    for key in _NEW_KEYS:
        assert f'"{key}"' not in zh, key


def test_sw_version_bumped_with_changelog():
    sw = _sw()
    m = re.search(r"const VERSION = 'v(\d+)';", sw)
    assert m
    ver = int(m.group(1))
    assert ver >= 180
    line = next(
        (
            ln
            for ln in sw.splitlines()
            if ln.startswith("// v") and "景点清单确认" in ln
        ),
        "",
    )
    assert line, "sw.js 头部缺本功能的变更日志"
    # 日志条目的版本号必须与当前 VERSION 一致（被并行轮顺延时一起改）
    assert line.startswith(f"// v{ver} ")


# --- 真源码求值 -------------------------------------------------------------


def test_site_list_card_renders_groups_and_submits_kept_plus_tapped_alts():
    """按城市分组、默认项蓝色、备选默认不选；点选备选/点掉默认项后提交的
    mandatory=仍为蓝色的名字，all=清单+全部备选。"""
    html = _html()
    card = re.search(r"function planSiteListCard\(holder, body\) \{[\s\S]*?\n\}", html)
    assert card, "planSiteListCard 源码抽取失败"
    script = (
        "(async () => {\n"
        + _STUBS
        + "const siteReplyNode = (text) => el('<div>' + text + '</div>');\n"
        + "const planAltChip = () => el('<div></div>');\n"
        + "let sent = null;\n"
        + "const planConfirmSites = (all, must, seq, opts) => { sent = { all, "
        "must: Array.from(must), seq, opts }; };\n"
        + "const holder = el('<div></div>');\n"
        + "const body = "
        + json.dumps(_BODY, ensure_ascii=False)
        + ";\n"
        + card.group(0)
        + "\n"
        + r"""
planSiteListCard(holder, body);
const box = holder.children[0];
const has = (n, cls) => n.html.indexOf(cls) >= 0;
const BLUE = "#2563eb";
const cards = box.children.filter(c => has(c, 'class="card"'));
const nameOf = (n) => (n.html.match(/data-name="([^"]+)"/) || [])[1];
const chipInfo = (n) => ({ name: nameOf(n), on: n.style.background === BLUE });
const chipsOf = (card) => card.children
  .filter(c => has(c, 'class="chips"'))
  .map(row => row.children.map(chipInfo));
const mutedOf = (card) => card.children
  .filter(x => has(x, 'class="muted"'))
  .map(x => x.html);
const out = {
  intro: box.children[0].html,
  titles: cards.map(c => c.children[0].html),
  groups: cards.map(chipsOf),
  muted: cards.map(mutedOf),
  boxes: siteChipBoxes.length,
};
const find = (name) => created
  .filter(n => nameOf(n) === name && has(n, 'site-pop-chip'))
  .pop();
find("八达岭长城").onclick();
find("天坛").onclick();
const okBtn = box.children[box.children.length - 1].children[0];
out.okLabel = okBtn.html;
okBtn.onclick({ target: okBtn });
out.sent = sent;
console.log(JSON.stringify(out));
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
"""
    )
    out = json.loads(_node(script))
    assert out["intro"] == "<div>" + _BODY["reply"] + "</div>"
    assert out["titles"] == ["<div><b>上海</b></div>", "<div><b>北京</b></div>"]
    # 每城两排：已排景点（默认蓝）＋「未纳入」备选（默认不选）
    assert out["groups"] == [
        [
            [{"name": "外滩", "on": True}, {"name": "豫园", "on": True}],
            [{"name": "上海博物馆", "on": False}],
        ],
        [
            [{"name": "故宫博物院", "on": True}, {"name": "天坛", "on": True}],
            [{"name": "八达岭长城", "on": False}],
        ],
    ]
    assert out["muted"] == [
        ['<div class="muted">未纳入：</div>'],
        ['<div class="muted">未纳入：</div>'],
    ]
    assert out["boxes"] == 1
    assert out["okLabel"] == '<button class="chip">✅ 确认，按此规划</button>'
    # all = 清单在前、全部备选在后（后端只认名单，不看顺序）
    assert out["sent"] == {
        "all": ["外滩", "豫园", "故宫博物院", "天坛", "上海博物馆", "八达岭长城"],
        "must": ["外滩", "豫园", "故宫博物院", "八达岭长城"],
        "seq": None,
        "opts": {"planRound": True, "kept": _SITES},
    }


def test_plan_confirm_sites_echo_and_payload():
    """清单轮：回显按保留/去掉/加入三段说、占位文案换新；读点轮文案不变。"""
    html = _html()
    fn = re.search(
        r"async function planConfirmSites\(allSites, must, sequence, opts\) \{"
        r"[\s\S]*?\n\}",
        html,
    )
    assert fn, "planConfirmSites 源码抽取失败"
    script = (
        "(async () => {\n"
        + _STUBS
        + r"""
const msgs = [];
const addMsg = (_f, who, text) => {
  msgs.push(who + ":" + text);
  return el("<div></div>");
};
const planSession = { session_id: "sid", state: "site_confirm" };
let posted = null;
const api = async (path, payload) => {
  posted = {
    path,
    payload: JSON.parse(JSON.stringify(payload)),
  };
  return { state: "ready", plan: { days: [] } };
};
const planRenderSafe = () => {};
const closeSiteChipBoxes = () => {};
const planSend = () => {};
const detailText = (d) => String(d);
const failToast = () => {};
"""
        + fn.group(0)
        + "\n"
        + r"""
const kept = ["外滩", "豫园", "故宫博物院", "天坛"];
const must = new Set(["外滩", "豫园", "故宫博物院", "八达岭长城"]);
const opts = { planRound: true, kept: kept };
await planConfirmSites(kept.concat(["八达岭长城"]), must, null, opts);
const out = { plan: { posted, msgs: msgs.slice() } };
msgs.length = 0; posted = null; planSession.state = "site_confirm";
await planConfirmSites(["西湖", "灵隐寺"], new Set(["西湖"]), "keep", undefined);
out.legacy = { posted, msgs: msgs.slice() };
console.log(JSON.stringify(out));
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
"""
    )
    out = json.loads(_node(script))
    assert out["plan"]["msgs"] == [
        # 「保留」不含「加入」的名字：两段分开说
        "user:✅ 景点确认：外滩、豫园、故宫博物院；去掉：天坛；加入：八达岭长城",
        "sys:⏳ 正在按你的确认整理行程…",
    ]
    assert out["plan"]["posted"] == {
        "path": "/api/v1/plan/sid/sites/confirm",
        "payload": {"mandatory": ["外滩", "豫园", "故宫博物院", "八达岭长城"]},
    }
    assert out["legacy"]["msgs"] == [
        "user:✅ 必去：西湖",
        "sys:⏳ 正在写入心愿单…",
    ]
    assert out["legacy"]["posted"]["payload"] == {
        "mandatory": ["西湖"],
        "sequence": "keep",
    }
