"""报告日期筛选：上海自然日 → naive UTC 区间，与 generated_at（utcnow）对齐。"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from zoneinfo import ZoneInfo

from app.utils import report_calendar_days_to_utc_naive_range, utcnow


def test_single_shanghai_day_maps_to_utc_window():
    lo, hi = report_calendar_days_to_utc_naive_range(date(2026, 5, 13), date(2026, 5, 13))
    assert lo == datetime(2026, 5, 12, 16, 0, 0)
    assert hi == datetime(2026, 5, 13, 16, 0, 0)
    # 上海 5/13 凌晨 1 点 = UTC 5/12 17 点，应落在区间内
    assert lo <= datetime(2026, 5, 12, 17, 0, 0) < hi


def test_from_only_sets_lower_bound():
    lo, hi = report_calendar_days_to_utc_naive_range(date(2026, 1, 2), None)
    assert lo == datetime(2026, 1, 1, 16, 0, 0)
    assert hi is None


def test_to_only_sets_upper_bound():
    lo, hi = report_calendar_days_to_utc_naive_range(None, date(2026, 1, 2))
    assert lo is None
    assert hi == datetime(2026, 1, 2, 16, 0, 0)


def test_span_multiple_days():
    lo, hi = report_calendar_days_to_utc_naive_range(date(2026, 1, 1), date(2026, 1, 3))
    assert hi - lo == timedelta(days=3)


def test_utcnow_is_naive_and_close_to_now():
    from datetime import timezone

    now = utcnow()
    assert now.tzinfo is None
    delta = abs((datetime.now(timezone.utc).replace(tzinfo=None) - now).total_seconds())
    assert delta < 2


def test_calendar_today_matches_shanghai_not_utc_date():
    from datetime import timezone

    from app.utils import calendar_today

    sh = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    utc_d = datetime.now(timezone.utc).date()
    got = calendar_today()
    assert got == sh
    if sh != utc_d:
        assert got != utc_d
