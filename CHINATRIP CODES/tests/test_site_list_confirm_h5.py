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
    "plan.sites.wishTitle",
    "plan.sites.extraTitle",
    "plan.sites.plannedTitle",
    "plan.sites.addHint",
    "plan.sites.addBtn",
    "plan.sites.capNote",
    "plan.sites.capOver",
)
_ALL_NAMES = [*_SITES, "上海博物馆", "八达岭长城", "田子坊"]
_BODY = {
    "state": "site_confirm",
    "sites_source": "plan",
    "sites": _SITES,
    "site_cities": {n: ("上海" if i < 2 else "北京") for i, n in enumerate(_SITES)}
    | {"上海博物馆": "上海", "八达岭长城": "北京", "田子坊": "上海"},
    "site_kinds": {n: "sight" for n in _ALL_NAMES},
    "site_names_en": {},
    "site_groups": [
        {
            "city": "上海",
            "sites": _SITES[:2],
            "wishes": ["田子坊"],
            "alts": ["上海博物馆"],
        },
        {"city": "北京", "sites": _SITES[2:], "wishes": [], "alts": ["八达岭长城"]},
    ],
    "site_capacity": {"上海": 4, "北京": 4},
    "reply": "先按你的天数排了一版行程",
}

_STUBS = r"""
const created = [];
// textContent 置空 = 清子节点（真 DOM 语义）——卡面重绘靠这一句，桩不实现
// 就会把新旧两批全部留着，断言读到的是旧节点。
const mk = () => ({ html: "", style: {}, children: [], onclick: null, _text: "",
  get textContent() { return this._text; },
  set textContent(v) { this._text = v; if (!v) this.children.length = 0; },
  appendChild(c) { this.children.push(c); return c; } });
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
    # 行序即优先级（2026-12-04 用户令）：手填 > 心愿单 > 已排 > 未纳入
    order = [
        html.index('"plan.sites.extraTitle"'),
        html.index('"plan.sites.wishTitle"'),
        html.index('"plan.sites.plannedTitle"'),
        html.index('"plan.sites.notIncluded"'),
    ]
    assert order == sorted(order), order
    assert 'I18N.tf("plan.sites.confirmPlan", "✅ 确认，按此规划")' in html
    assert (
        "planConfirmSites(all, must, null, { planRound: true, "
        "kept: kept, extra: extraByCity })"
        in html
    )
    for key in _NEW_KEYS:
        # 行序驱动的四条（extraTitle/wishTitle/plannedTitle/notIncluded）中文
        # 兜底必须贴在 tf() 调用点上——写成 rows 三列数组时 ops/check_h5_static.js
        # 的 EN 残留门会把中文字面量判成漏翻（2026-12-04 实测 4 FAIL）。
        assert f'"{key}"' in html, key
        assert f'"{key}": "' in en, key
        assert f'I18N.tf("{key}",' in html, key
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
    ours = [
        ln for ln in sw.splitlines() if ln.startswith("// v") and "景点清单确认" in ln
    ]
    assert ours, "sw.js 头部缺本功能的变更日志"
    # 本功能的日志条目必须已被当前 VERSION 覆盖：并行会话顺延 bump（v185 之类）
    # 之后 VERSION 更高是正常的，反过来（日志写着 vN 但壳还是 vN-1）才是漏 bump。
    versions = [int(re.match(r"// v(\d+)", ln).group(1)) for ln in ours]
    assert ver >= max(versions), (ver, versions)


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
        "must: Array.from(must), seq, opts: JSON.parse(JSON.stringify(opts)) }; };\n"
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
const inner = (card) => card.children[1];   // bodyBox：标题与补充输入行之外
const addRow = (card) => card.children[2];
const chipsOf = (card) => inner(card).children
  .filter(c => has(c, 'class="chips"'))
  .map(row => row.children.map(chipInfo));
const mutedOf = (card) => inner(card).children
  .filter(x => has(x, 'class="muted"'))
  .map(x => x.html);
const capOf = (card) => (inner(card).children
  .filter(x => has(x, 'class="muted site-cap-note"'))[0] || {}).textContent || "";
const out = {
  intro: box.children[0].html,
  titles: cards.map(c => c.children[0].html),
  groups: cards.map(chipsOf),
  muted: cards.map(mutedOf),
  cap: cards.map(capOf),
  addRows: cards.map(c => addRow(c).children.length),
  addHtml: addRow(cards[0]).html,
  addHtmls: cards.map(c => addRow(c).children.map(x => x.html)),
  boxes: siteChipBoxes.length,
};
const find = (name) => created
  .filter(n => nameOf(n) === name && has(n, 'site-pop-chip'))
  .pop();
find("八达岭长城").onclick();
find("天坛").onclick();
// 每城补充输入框：填完点「＋ 加入本城」→ chip 进本城并默认勾选
const inp = addRow(cards[0]).children[0];
inp.value = "M50创意园";
addRow(cards[0]).children[1].onclick();
out.capAfterAdd = capOf(cards[0]);
inp.value = "武康路";
addRow(cards[0]).children[1].onclick();
out.capOver = capOf(cards[0]);
// 手填点单独成排（不再混进「未纳入」），且排在最高优先级的第一行
out.rowsAfterAdd = chipsOf(cards[0]);
out.mutedAfterAdd = mutedOf(cards[0]);
const okBtn = box.children[box.children.length - 1].children[0];
out.okLabel = okBtn.html;
okBtn.onclick({ target: okBtn });
out.sent = sent;
// 手填的名字恰好也是服务端备选（上海博物馆）：只留在手填排、计数不重复
inp.value = "上海博物馆";
addRow(cards[0]).children[1].onclick();
out.capDup = capOf(cards[0]);
out.rowsDup = chipsOf(cards[0]);
out.mutedDup = mutedOf(cards[0]);
console.log(JSON.stringify(out));
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
"""
    )
    out = json.loads(_node(script))
    assert out["intro"] == "<div>" + _BODY["reply"] + "</div>"
    assert out["titles"] == ["<div><b>上海</b></div>", "<div><b>北京</b></div>"]
    # 每城按优先级排版（2026-12-04 用户令）：手填 > 心愿单 > 已排 > 未纳入
    assert out["groups"] == [
        [
            [{"name": "田子坊", "on": True}],
            [{"name": "外滩", "on": True}, {"name": "豫园", "on": True}],
            [{"name": "上海博物馆", "on": False}],
        ],
        [
            [{"name": "故宫博物院", "on": True}, {"name": "天坛", "on": True}],
            [{"name": "八达岭长城", "on": False}],
        ],
    ]
    assert out["muted"] == [
        [
            '<div class="muted">❤️ 心愿单（默认选上，点一下取消）：</div>',
            '<div class="muted">📍 已排景点（点一下取消）：</div>',
            '<div class="muted">未纳入：</div>',
        ],
        [
            '<div class="muted">📍 已排景点（点一下取消）：</div>',
            '<div class="muted">未纳入：</div>',
        ],
    ]
    # 容量提示：本城可排几个 / 已选几个；超了说会扣减
    assert out["cap"] == ["已选 3 / 本城本次可排 4 个", "已选 2 / 本城本次可排 4 个"]
    # 每城一个补充输入框 + 一个加入按钮
    assert out["addRows"] == [2, 2]
    assert 'class="chips site-add-row"' in out["addHtml"]
    assert "site-add-in" in out["addHtmls"][0][0]
    assert "加入本城" in "".join(out["addHtmls"][1])
    assert out["boxes"] == 1
    assert out["okLabel"] == '<button class="chip">✅ 确认，按此规划</button>'
    assert out["capAfterAdd"] == "已选 4 / 本城本次可排 4 个"
    assert out["capOver"] == (
        "已选 5 / 本城本次可排 4 个，超出 1 个——"
        "按 手填/对话 > 心愿单 > 已排 > 未纳入 的优先级扣减并告知"
    )
    # 手填排最前（优先级最高）、默认勾选；「未纳入」面里不再重复出现
    assert out["mutedAfterAdd"][0] == (
        '<div class="muted">✍️ 你点名/补充的（优先排入，点一下取消）：</div>'
    )
    assert out["rowsAfterAdd"][0] == [
        {"name": "M50创意园", "on": True},
        {"name": "武康路", "on": True},
    ]
    assert [c["name"] for c in out["rowsAfterAdd"][3]] == ["上海博物馆"]
    # 手填点与备选同名：只出现一次（手填排），已选计数不重复（5 个 + 新选 1 = 6，
    # 若不去重会算成 7，因为同一名字既在备选又在手填）
    assert out["capDup"].startswith("已选 6 / 本城本次可排 4 个，超出 2 个——")
    assert [c["name"] for c in out["rowsDup"][0]] == [
        "M50创意园",
        "武康路",
        "上海博物馆",
    ]
    assert out["mutedDup"] == [
        '<div class="muted">✍️ 你点名/补充的（优先排入，点一下取消）：</div>',
        '<div class="muted">❤️ 心愿单（默认选上，点一下取消）：</div>',
        '<div class="muted">📍 已排景点（点一下取消）：</div>',
    ]
    # all = 已排 + 心愿 + 备选 + 手填（后端按优先级分档，不看提交顺序）
    assert out["sent"] == {
        "all": [
            "外滩",
            "豫园",
            "故宫博物院",
            "天坛",
            "田子坊",
            "上海博物馆",
            "八达岭长城",
            "M50创意园",
            "武康路",
        ],
        "must": [
            "外滩",
            "豫园",
            "故宫博物院",
            "田子坊",
            "八达岭长城",
            "M50创意园",
            "武康路",
        ],
        "seq": None,
        "opts": {
            "planRound": True,
            "kept": _SITES,
            "extra": {"上海": ["M50创意园", "武康路"]},
        },
    }


def test_named_scheduled_sites_share_the_top_priority_row():
    """用户点名要的（必去/自建，后端以 wants 下发）即便已被排进行程，也与
    手填点同处最高一排——与后端「手填/对话输入 > 心愿单 > 已排 > 备选」
    同一口径，否则「行序即优先级」就在卡面上撒谎。"""
    html = _html()
    card = re.search(r"function planSiteListCard\(holder, body\) \{[\s\S]*?\n\}", html)
    assert card, "planSiteListCard 源码抽取失败"
    body = {
        "state": "site_confirm",
        "sites_source": "plan",
        "sites": ["南京路步行街", "外滩", "豫园"],
        "site_cities": {
            n: "上海" for n in ("南京路步行街", "外滩", "豫园", "田子坊", "上海博物馆")
        },
        "site_kinds": {},
        "site_names_en": {},
        "site_groups": [
            {
                "city": "上海",
                "wants": ["南京路步行街"],
                "sites": ["外滩", "豫园"],
                "wishes": ["田子坊"],
                "alts": ["上海博物馆"],
            }
        ],
        "site_capacity": {"上海": 3},
        "reply": "r",
    }
    script = (
        "(async () => {\n"
        + _STUBS
        + "const siteReplyNode = (text) => el('<div>' + text + '</div>');\n"
        + "const planAltChip = () => el('<div></div>');\n"
        + "let sent = null;\n"
        + "const planConfirmSites = (all, must, seq, opts) => { sent = { all, "
        "must: Array.from(must) }; };\n"
        + "const holder = el('<div></div>');\n"
        + "const body = "
        + json.dumps(body, ensure_ascii=False)
        + ";\n"
        + card.group(0)
        + "\n"
        + r"""
planSiteListCard(holder, body);
const box = holder.children[0];
const cardEl = box.children.filter(c => c.html.indexOf('class="card"') >= 0)[0];
const inner = cardEl.children[1];
const has = (n, cls) => n.html.indexOf(cls) >= 0;
const BLUE = "#2563eb";
const nameOf = (n) => (n.html.match(/data-name="([^"]+)"/) || [])[1];
const rows = inner.children.filter(c => has(c, 'class="chips"'))
  .map(r => r.children.map(n => ({ name: nameOf(n),
    on: n.style.background === BLUE })));
const muted = inner.children.filter(x => has(x, 'class="muted"')).map(x => x.html);
const cap = inner.children.filter(x => has(x, 'site-cap-note'))[0].textContent;
console.log(JSON.stringify({ rows, muted, cap }));
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
"""
    )
    out = json.loads(_node(script))
    assert out["rows"] == [
        [{"name": "南京路步行街", "on": True}],
        [{"name": "田子坊", "on": True}],
        [{"name": "外滩", "on": True}, {"name": "豫园", "on": True}],
        [{"name": "上海博物馆", "on": False}],
    ]
    assert out["muted"] == [
        '<div class="muted">✍️ 你点名/补充的（优先排入，点一下取消）：</div>',
        '<div class="muted">❤️ 心愿单（默认选上，点一下取消）：</div>',
        '<div class="muted">📍 已排景点（点一下取消）：</div>',
        '<div class="muted">未纳入：</div>',
    ]
    # 计数按合并后的不重复名单：wants 1 + 已排 2 + 心愿 1 = 4
    assert (
        out["cap"] == "已选 4 / 本城本次可排 3 个，超出 1 个——"
        "按 手填/对话 > 心愿单 > 已排 > 未纳入 的优先级扣减并告知"
    )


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
// 每城补充输入框：只回传仍勾着的（点掉的手填点不发）
msgs.length = 0; posted = null; planSession.state = "site_confirm";
await planConfirmSites(
  await planConfirmSites(kept.concat(["M50创意园", "武康路"]), new Set([...kept, "M50创意园"]),
  null, { planRound: true, kept: kept, extra: { "上海": ["M50创意园", "武康路"] } });
out.extra = { posted, msgs: msgs.slice() };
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
    assert out["extra"]["posted"] == {
        "path": "/api/v1/plan/sid/sites/confirm",
        "payload": {
            "mandatory": [
                "外滩",
                "豫园",
                "故宫博物院",
                "天坛",
                "M50创意园",
            ],
            "extra": {"上海": ["M50创意园"]},
        },
    }
