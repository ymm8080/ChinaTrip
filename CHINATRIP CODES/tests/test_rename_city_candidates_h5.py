"""行程卡「✏️ 换景点」面板按城市列全部候选（2026-12-03 回归）。

线上实证：面板打开时拿当前站点全名当关键字检索并排除自身，长名/唯一名
站点恒得零条候选（7 个站点里 6 个空列表），用户看到的就是「按城市列候选」
功能消失。本文件锁住新接线：打开即走同城候选池、关键字检索仍在、SW 拉新。
"""

from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"


def _html() -> str:
    return (STATIC / "index.html").read_text(encoding="utf-8")


def _source() -> str:
    html = _html()
    m = re.search(r"function startRenameEditor\([\s\S]*?\n\}", html)
    assert m, "startRenameEditor 源码抽取失败"
    return m.group(0)


def test_rename_panel_opens_with_city_candidate_pool():
    src = _source()
    assert 'const listCity = () => {' in src
    assert '/api/pois/candidates?city=' in src
    assert "listCity(); // 打开即列出该城候选池" in src
    # 关键字检索路径仍在（用户打字后照旧按名字搜）
    assert 'const search = () => {' in src
    assert '/api/pois/search?q=' in src
    assert 'setTimeout(search, 250)' in src


def test_city_candidate_chip_has_bilingual_label():
    html = _html()
    assert 'I18N.tf("card.rename.allCandidates", "🏙 同城候选")' in html
    i18n = (STATIC / "i18n.js").read_text(encoding="utf-8")
    start = re.search(r'\n\s*"en": \{', i18n)
    assert start
    end = re.search(r'\n\s*"ja": \{', i18n[start.end() :])
    assert end
    en = i18n[start.start() : start.end() + end.start()]
    assert '"card.rename.allCandidates": "🏙 All in this city"' in en


def test_sw_bumped_for_city_candidate_shell():
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    m = re.search(r"const VERSION = 'v(\d+)';", sw)
    assert m
    assert int(m.group(1)) >= 183
    # 当前版本自己那一条日志必须写清本功能（不是「扫到任意一条」——旧版本
    # v182 的日志也含「景点清单确认」，按整文件首条命中会永远指到旧行）
    line = next(
        (
            ln
            for ln in sw.splitlines()
            if ln.startswith(f"// v{m.group(1)} ") and "景点清单确认" in ln
        ),
        "",
    )
    assert line, f"当前版本 v{m.group(1)} 缺本功能的变更日志"
