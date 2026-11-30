# -*- coding: utf-8 -*-
"""R62 守门：个人主页「出行 App 注册流水线」接线（纯静态）。

用户令（2026-11-29）：保存出行人后到美团/高德/Trip.com/Booking/Agoda/12306/飞猪
注册登录；邮箱必收验证码；注册成功要显示在个人页面。
- 邮箱必填：表单 required + tvSave 先校验邮箱（缺/格式错都拦）再提交；
- 面板：arProgress/arGrid/arSheet 三容器；App 清单只来自后端目录接口；
- 流水线：arStart 点击手势内同步 window.open(官方注册页) → POST …/start；
  失败即关窗并按 missing 提示；不直接 fetch、不向第三方页面注入或提交；
- 状态回写：PUT /api/v1/travelers/{id}/apps/{app_id}（三种状态）；
- 名片徽章：tvLoad 行里挂 arBadges(t)；
- i18n en 词条齐；sw 版本下限守门 + changelog（并行会话继续 bump 不误红）。
"""

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"

AR_KEYS = (
    "me.ar.title",
    "me.ar.notice",
    "me.ar.empty",
    "me.ar.progress",
    "me.ar.coreDone",
    "me.ar.allDone",
    "me.ar.core",
    "me.ar.st.pending",
    "me.ar.st.opened",
    "me.ar.st.registered",
    "me.ar.st.verified",
    "me.ar.go",
    "me.ar.goAgain",
    "me.ar.markRegistered",
    "me.ar.markVerified",
    "me.ar.reset",
    "me.ar.saved",
    "me.ar.notReady",
    "me.ar.opened",
    "me.ar.sheetTitle",
    "me.ar.copyEmail",
    "me.ar.copied",
    "me.ar.afterSave",
    "me.tv.needEmail",
    "me.tv.badEmail",
)


def _html() -> str:
    return (STATIC / "index.html").read_text(encoding="utf-8")


def _module(html: str) -> str:
    """流水线模块整段（含头注）——从模块头注到下一个分节注释。"""
    start = html.index("/* ================= 出行 App 注册流水线（R62）")
    return html[start : html.index("/* ================= 订单回填", start)]


def test_email_mandatory_in_form_and_save():
    html = _html()
    assert html.count('id="tvEmail" required') == 1
    assert 'I18N.tf("me.tv.needEmail", "邮箱必填：各平台用邮箱接收验证码")' in html
    assert 'I18N.tf("me.tv.badEmail", "邮箱格式不对，请检查")' in html
    # 邮箱校验先于提交（都在 tvSave 处理器内）
    save_at = html.index('document.getElementById("tvSave").onclick')
    end_at = html.index('document.getElementById("tvRefresh").onclick', save_at)
    seg = html[save_at:end_at]
    assert (
        seg.index("me.tv.needEmail")
        < seg.index("me.tv.badEmail")
        < seg.index('api("/api/v1/travelers"')
    )


def test_panel_containers_and_catalog_source():
    html = _html()
    for cid in ("arProgress", "arGrid", "arSheet"):
        assert html.count(f'id="{cid}"') == 1, cid
    assert html.count('data-i18n="me.ar.title"') == 1
    assert html.count('api("/api/v1/app-catalog", undefined, "GET")') == 1
    assert "if (!AR.catalog) arInit().catch(failToast);" in html
    # 语言切换后目录作废重取（英文模式下面板里的 App 说明不能还是中文）
    assert html.count("AR.catalog = null;") == 1
    assert (
        'window.addEventListener("i18n:change", () => {\n  AR.catalog = null;'.replace(
            "\n", "\r\n" if "\r\n" in html else "\n"
        )
        in html
    )
    # 目录未到时面板不画；到了以后重画名片徽章（徽章用目录里的 App 名）
    assert 'if (!AR.catalog) { prog.innerHTML = ""; return; }' in html
    assert "if (TV.loaded) await tvLoad();" in html


def test_pipeline_start_wiring():
    mod = _module(_html())
    start = mod.index("function arStart(app) {")
    seg = mod[start : mod.index("async function arSet(appId, status) {", start)]
    # 就绪预检 → 同步开窗（先于回写，点击手势内）→ 断 opener → 回写 opened
    assert seg.index("arMissing(t, app)") < seg.index("window.open(app.signup_url")
    assert seg.index("window.open(app.signup_url") < seg.index('"/start"')
    assert "if (win) win.opener = null;" in seg
    assert '/apps/" + app.id + "/start"' in seg
    # 后端判资料不齐：关窗 + 按 missing 逐条提示
    assert "if (win) win.close();" in seg and "err.detail.missing" in seg
    # 开页用的 URL 只来自后端目录（signup_url），H5 不拼第三方地址
    assert "https://" not in seg


def test_no_third_party_injection_or_direct_fetch():
    mod = _module(_html())
    assert "fetch(" not in mod  # 只走 api()（同源后端）
    assert "XMLHttpRequest" not in mod and "eval(" not in mod
    # 模块头注把边界写明：不代填、不碰验证码
    assert "程序不代填第三方页面、不碰验证码" in mod


def test_status_writeback_and_buttons():
    html = _html()
    assert (
        'api("/api/v1/travelers/" + t.id + "/apps/" + appId, { status: status }, "PUT")'
        in html
    )
    for status in ("registered", "verified", "pending"):
        assert f'arSet(app.id, "{status}")' in html, status
    # 状态机等级表与后端 STATUSES 同序
    level = "const AR_LEVEL = { pending: 0, opened: 1, registered: 2, verified: 3 };"
    assert level in html


def test_badges_on_traveler_card():
    html = _html()
    assert html.count("function arBadges(t) {") == 1
    assert html.count("+ arBadges(t) +") == 1  # 恰在出行人名片首行
    # 列表渲染与空列表两条路径都重画面板
    tv = html.index("async function tvLoad() {")
    seg = html[tv : html.index('document.getElementById("tvSave").onclick', tv)]
    assert seg.count("arRender();") == 2
    assert "AR.travelers = items;" in seg
    # 保存出行人后把视线带到流水线（替代「自动跳第三方注册」）
    assert "arAfterSave();" in html and "function arAfterSave() {" in html


def test_frontend_missing_check_matches_backend_catalog():
    """前端预检与后端 needs 码同名：cn_phone / passport。"""
    html = _html()
    assert 'n === "cn_phone" && !/^\\+?(86|852|853|886)/.test(phone)' in html
    assert 'n === "passport" && t.doc_type !== "passport"' in html


def test_after_save_hint_is_cancelled_by_later_toasts():
    """保存后的延迟「下一步」提示：后续去注册/标记/复制先取消它。

    线上走查实录：保存链路本身要几秒，1.5 秒的定时提示会晚于用户随后的
    「已打开注册页」提示落下并把它盖掉。
    """
    html = _html()
    mod = _module(html)
    assert "function arCancelAfter() {" in mod
    assert "AR.afterTimer = setTimeout(" in mod  # 定时器句柄留档，才撤得掉
    # 调用点恰 4 处：保存后重置、复制、去注册、回写状态
    assert mod.count("arCancelAfter();") == 4
    # 三处提示入口的第一句就是撤旧提示（函数头下一行）
    flat = mod.replace("\r\n", "\n")
    for head in (
        "function arCopyText(text) {",
        "function arStart(app) {",
        "async function arSet(appId, status) {",
    ):
        assert head + "\n  arCancelAfter();" in flat, head


def test_i18n_en_words():
    txt = (STATIC / "i18n.js").read_text(encoding="utf-8")
    for key in AR_KEYS:
        assert f'"{key}":' in txt, key
    assert '"me.ar.st.verified": "Signed in & ready",' in txt


def test_sw_bumped_with_changelog():
    txt = (STATIC / "sw.js").read_text(encoding="utf-8")
    m = re.search(r"const VERSION = 'v(\d+)';", txt)
    assert m and int(m.group(1)) >= 181  # 下限守门：并行会话继续 bump 不误红
    # v179 / v180 被并行轮先用（打车段去重 / 餐卡美团 URI），本轮顺延 v181
    assert "// v181 2026-11-29: 个人主页「出行 App 注册流水线」" in txt


def test_connectivity_hint_wiring():
    """来华上网 / 手机号提示：按出行人号码归属渲染，文案只来自后端目录。"""
    mod = _module(_html())
    assert "function arConnectivityKey(t) {" in mod
    assert "function arConnectivityHtml(t) {" in mod
    # 与后端 connectivity_key 同口径：带不带「+」都认，四地之外算 other
    assert 'return /^\\+?(86|852|853|886)/.test(phone) ? "ok" : "other";' in mod
    # 文案不落 H5：取自后端目录的 connectivity（中文由后端按语言下发）
    assert "AR.catalog.connectivity" in mod
    assert 'data-ar="connectivity"' in mod
    # 挂在就绪进度行之后
    render = mod[mod.index("function arRender() {") :]
    assert "+ arConnectivityHtml(t);" in render
