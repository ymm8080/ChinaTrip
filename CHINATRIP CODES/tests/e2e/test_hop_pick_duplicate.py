"""返程班次只在返程卡上列出，不在早晨去程班次之下重复显示。

用户报 `it-d5ce80e6bc4d · 慕田峪长城行程`（2026-12-04）：返程班次已经在
下午 15:30 显示出来，就不应该在早晨去程班次之下再显示一遍。真浏览器渲染
真实 `planCard`，断言用户看得见的行：去程卡只有「去程班次」一行，返程卡
只有「返程班次」一行；返程班次不在去程班次之下重复。
"""

import json
import pathlib

import pytest

pytest.importorskip("playwright.sync_api")

from playwright.sync_api import expect  # noqa: E402

pytestmark = pytest.mark.e2e

_FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "mutianyu_day1.json"

_RENDER_JS = """(plan) => {
    const host = document.createElement('div');
    host.id = '__hop_test_host';
    document.body.appendChild(host);
    host.appendChild(planCard(plan));
}"""


def _render_mutianyu_day(page) -> None:
    plan = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    page.evaluate(_RENDER_JS, plan)


def test_morning_outbound_does_not_duplicate_return_shift(e2e):
    e2e.goto()
    page = e2e.page
    page.wait_for_function("() => typeof planCard === 'function'")
    _render_mutianyu_day(page)

    host = page.locator("#__hop_test_host")

    # 早晨去程卡（access-out-*）：只有「去程班次」一行，不在其下再出「返程班次」
    outbound = host.locator('.visit-block[data-id^="access-out-"]').first
    out_picks = outbound.locator(".hop-picks")
    expect(out_picks).to_have_count(1)
    expect(outbound.locator('[data-dir="return"].hop-pick')).to_have_count(0)
    out_text = outbound.inner_text() or ""
    assert "去程班次" in out_text
    assert "返程班次" not in out_text, (
        "早晨去程卡上不应在去程班次之下再显示返程班次：\n" + out_text
    )
    # 去程班次本身仍在
    expect(outbound.locator('[data-dir="out"].hop-pick').first).to_be_visible()

    # 返程班次仍在自己的返程卡上显示（含 15:30 返程班），不是被删掉而是不重复
    return_chips = host.locator('[data-dir="return"].hop-pick')
    assert return_chips.count() >= 1, "返程班次应仍在返程卡上显示"
    chip_texts = [t.strip() for t in return_chips.all_inner_texts()]
    assert "15:30" in chip_texts, f"15:30 返程班应在返程班次里：{chip_texts}"
    assert "返程班次" in (host.inner_text() or "")

    assert e2e.page_errors == [], f"页面抛异常：{e2e.page_errors}"
