# -*- coding: utf-8 -*-
"""R75b：文内日期区间的跨月/跨年滚年归一（2026-12-01）。

逐族独立滚年在月界翻转后把区间两端推到不同年：12 月起
「11月30号到12月7号」跑出负跨度（test_r22 solo 红根因）、
「12月30号到1月5号」元旦区间跑出 371 天——双双 None。归一后
结果与「今天」解耦（任意日期运行断言恒成立）。
"""

from app.api.plan import _text_date_span_days


def test_cross_year_future_interval():
    """元旦跨年区间：7 天（修复前 371 天 → None）。"""
    assert _text_date_span_days("12月30号到1月5号") == 7


def test_cross_month_interval_any_today():
    """跨月区间（r22 回归文本）：8 天，与运行日期解耦。"""
    assert _text_date_span_days("11月30号到12月7号") == 8
    assert _text_date_span_days("Nov 30 to Dec 7") == 8


def test_cross_year_interval_en():
    assert _text_date_span_days("Dec 30 to Jan 5") == 7


def test_same_month_bare_shapes_unchanged():
    """既有裸号区间形状零变化。"""
    assert _text_date_span_days("12月10日到13号") == 4
    assert _text_date_span_days("Dec 10 to 13") == 4


def test_ymd_absolute_pair():
    """YMD 绝对年端点 + 月日端点的区间（动态年防过期）。"""
    from datetime import date, timedelta

    y = (date.today() + timedelta(days=400)).year
    assert _text_date_span_days("%d-01-20到%d-01-25" % (y, y)) == 6


def test_single_date_still_none():
    assert _text_date_span_days("12月10号出发") is None


def test_over_30_days_still_none():
    """归一后跨度仍受 1..30 闸约束。"""
    assert _text_date_span_days("12月1号到2月20号") is None
