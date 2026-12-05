# -*- coding: utf-8 -*-
"""R88：交通卡（transfer）卡名后不再重复「（城市）N 分钟」。

用户实报 2026-12-05：`🚌 去程 · 前门大街北口（北京旅游集散中心发车点） →
班车约98分（北京）98 分钟`——卡名自带「班车约 N 分」，卡后再挂城市+时长，
同一时长在标题里写了两遍；城市也早就在卡名与 📍 地址行里。

修法：planCard 里把「（城市）+ 时长」抽成 cardMeta，transfer 卡置空，
普通景点/餐饮/酒店卡照旧。断言只看接线，不做文案嗅探。
"""

from pathlib import Path


def _html() -> str:
    return (
        Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"
    ).read_text(encoding="utf-8")


def test_transfer_card_meta_suffix_suppressed():
    html = _html()
    assert 'const cardMeta = isTransferLeg ? "" : (' in html


def test_card_meta_used_after_transfer_name():
    """卡名分支之后必须接 cardMeta，而不是再硬拼「（城市）+ 时长」。"""
    html = _html()
    assert '") + cardMeta + tail + "</span>"' in html
    # 旧写法（名字链接后直挂城市括号）不得回归
    assert '") + I18N.tf("card.paren.pre","（") + esc(I18N.city(it.city))' not in html


def test_sight_card_still_shows_city_and_duration():
    """普通景点卡不受影响：cardMeta 仍走城市+时长（酒店/晨卡分支同源）。"""
    html = _html()
    assert (
        'I18N.tf("card.paren.suf","）") + (isNight ? hotelStayLabel(plan, it)' in html
    )


def test_card_meta_declared_before_use():
    """TDZ 守门：const cardMeta 必须在 blk 使用之前定义。"""
    html = _html()
    decl = html.index("const cardMeta = isTransferLeg")
    use = html.index("+ cardMeta + tail")
    assert decl < use, "cardMeta 定义在使用之后（TDZ）：decl=%d use=%d" % (decl, use)
