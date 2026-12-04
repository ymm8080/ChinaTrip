# 2026-12-04 用户实报：打开 https://localhost:8443/h5/ 还没填完结束城市/天数，
# 规划就自动触发了（「maybe last initory?」）。
# 根因：页末 autoOpenLatestItin() 一进页就 GET /itineraries → POST
# /plan/from-itinerary/{id}：新建编辑会话、预填参数表单、收起表单、强制切规划页、
# 渲染旧行程卡（服务端还会 heal/fill/refresh 腿）——填到一半被旧行程接管。
# 修法：撤掉打开即自动载入；进页永远是空白规划页，已存行程只能由用户在
# 「行程」页点 ✏️ 修改显式载入。
import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"
HTML = STATIC / "index.html"


def _html() -> str:
    return HTML.read_text(encoding="utf-8")


def test_boot_does_not_open_last_itinerary_or_create_session():
    html = _html()
    # 自动载入机制整体退场（含它专用的「用户动作代号」作废守卫）
    assert "autoOpenLatestItin" not in html
    assert "planTouch" not in html
    assert "planEpoch" not in html
    # 启动段（欢迎语 → 导入入口绑定）不得发任何建会话/载行程请求
    boot = html[
        html.index("/* ================= 欢迎语") : html.index("itinImportInit();")
    ]
    assert "plan/from-itinerary" not in boot
    assert 'api("/api/v1/plan/start"' not in boot
    # 进页仍是空白规划页：会话置空，参数表单照常显示
    assert "planSetSession(null);" in boot


def test_resume_itinerary_only_from_explicit_edit_button():
    html = _html()
    # 「行程」页每行的 ✏️ 修改仍是唯一载入入口，仍打 from-itinerary
    assert 'mk(I18N.tf("itin.edit", "✏️ 修改"), (b) => itinEdit(r, b));' in html
    assert 'api("/api/v1/plan/from-itinerary/" + r.itinerary_id, {})' in html
    # itinEdit 不再带自动载入的 auto/epoch 参数
    assert "async function itinEdit(r, btn, opts)" not in html
    assert "auto-open superseded" not in html


def test_loaded_itinerary_is_not_labelled_first_plan():
    html = _html()
    # 载入已存行程不是本轮新生成的初版：不得再打「初版行程已生成 ✅」横幅
    i = html.index('toast(I18N.tf("itin.editLoaded"')
    seg = html[i - 1200 : i]
    assert "planRenderSafe(holder, body, { first: false });" in seg
    assert "planRenderSafe(holder, body, { first: true });" not in seg


def test_sw_bumped_with_changelog():
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    m = re.search(r"const VERSION = 'v(\d+)';", sw)
    assert m, "VERSION line missing"
    assert int(m.group(1)) >= 189
    assert "v189 2026-12-04" in sw
