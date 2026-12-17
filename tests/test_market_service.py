"""回测行情层：多源回退、指数 symbol、缓存、盘中半截 K。全部用假 akshare，不访问外网。"""

from __future__ import annotations

import contextlib
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

import app.services.market_service as ms


def _sina_like(days: list[str], opens: list[float], closes: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.to_datetime(days).date,
            "open": opens,
            "high": [max(o, c) + 0.1 for o, c in zip(opens, closes)],
            "low": [min(o, c) - 0.1 for o, c in zip(opens, closes)],
            "close": closes,
            "volume": [1000.0] * len(days),
        }
    )


DAYS = ["2026-08-03", "2026-08-04", "2026-08-05"]


class FakeAk:
    def __init__(self, **impl):
        self.calls: list[str] = []
        self._impl = impl

    def __getattr__(self, name):
        impl = self._impl.get(name)

        def call(**kwargs):
            self.calls.append(name)
            if impl is None:
                raise AssertionError(f"unexpected call {name}")
            if isinstance(impl, Exception):
                raise impl
            return impl(**kwargs) if callable(impl) else impl

        return call


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr(ms, "_no_proxy", contextlib.nullcontext)
    ms.clear_history_cache()
    svc = ms.MarketDataService()
    yield svc
    ms.clear_history_cache()


def _use(monkeypatch, svc, fake: FakeAk) -> FakeAk:
    monkeypatch.setattr(svc, "_get_akshare", lambda: fake)
    return fake


def test_stock_history_prefers_sina_qfq_with_real_open(monkeypatch, service):
    seen: dict = {}

    def sina(**kw):
        seen.update(kw)
        return _sina_like(DAYS, [10.0, 10.5, 11.0], [10.2, 10.8, 11.1])

    fake = _use(monkeypatch, service, FakeAk(stock_zh_a_daily=sina))
    df = service.fetch_history("600519", date(2026, 8, 1), date(2026, 8, 31))
    assert fake.calls == ["stock_zh_a_daily"]
    assert seen == {"symbol": "sh600519", "adjust": "qfq"}
    assert list(df.columns[:6]) == ["日期", "开盘", "收盘", "最高", "最低", "成交量"]
    assert df["开盘"].tolist() == [10.0, 10.5, 11.0]
    assert df["收盘"].tolist() == [10.2, 10.8, 11.1]


def test_history_with_source_reports_source_and_keeps_it_in_cache(monkeypatch, service):
    """送 AI 要知道拿到的是不是前复权；缓存命中时也得报同一个源。成交额（新浪 amount）保留。"""
    sina = _sina_like(DAYS, [10.0, 10.5, 11.0], [10.2, 10.8, 11.1]).assign(amount=[1e6, 2e6, 3e6])
    fake = _use(monkeypatch, service, FakeAk(stock_zh_a_daily=sina))
    df, source = service.fetch_history_with_source("600519", date(2026, 8, 1), date(2026, 8, 31))
    assert source == "新浪前复权" and df["成交额"].tolist() == [1e6, 2e6, 3e6]
    _, again = service.fetch_history_with_source("600519", date(2026, 8, 4), date(2026, 8, 5))
    assert again == "新浪前复权" and fake.calls == ["stock_zh_a_daily"]


def test_value_em_fallback_is_flagged_unadjusted(monkeypatch, service):
    _use(
        monkeypatch,
        service,
        FakeAk(
            stock_zh_a_daily=ConnectionError("x"),
            stock_zh_a_hist_tx=ConnectionError("y"),
            stock_value_em=lambda **kw: pd.DataFrame({"数据日期": DAYS, "当日收盘价": [5.0, 5.1, 5.2]}),
        ),
    )
    _, source = service.fetch_history_with_source("000858", date(2026, 8, 1), date(2026, 8, 31))
    assert source == ms.UNADJUSTED_STOCK_SOURCE


def test_stock_history_falls_back_to_tencent_then_value_em(monkeypatch, service):
    fake = _use(
        monkeypatch,
        service,
        FakeAk(
            stock_zh_a_daily=ConnectionError("RemoteDisconnected"),
            stock_zh_a_hist_tx=lambda **kw: pd.DataFrame(),
            stock_value_em=lambda **kw: pd.DataFrame({"数据日期": DAYS, "当日收盘价": [5.0, 5.1, 5.2]}),
        ),
    )
    df = service.fetch_history("000858", date(2026, 8, 1), date(2026, 8, 31))
    assert fake.calls == ["stock_zh_a_daily", "stock_zh_a_hist_tx", "stock_value_em"]
    # 估值表只有收盘价：开盘以收盘顶替
    assert df["开盘"].tolist() == df["收盘"].tolist() == [5.0, 5.1, 5.2]


def test_tencent_symbol_prefix_for_shenzhen(monkeypatch, service):
    seen: dict = {}

    def tx(**kw):
        seen.update(kw)
        return pd.DataFrame(
            {"date": DAYS, "open": [1.0, 1.1, 1.2], "close": [1.0, 1.1, 1.2], "high": [1.3] * 3, "low": [0.9] * 3, "amount": [9.0] * 3}
        )

    _use(monkeypatch, service, FakeAk(stock_zh_a_daily=pd.DataFrame(), stock_zh_a_hist_tx=tx))
    df = service.fetch_history("300750", date(2026, 8, 1), date(2026, 8, 31))
    assert seen["symbol"] == "sz300750" and seen["adjust"] == "qfq"
    assert len(df) == 3


def test_stock_history_all_sources_failing_raises(monkeypatch, service):
    _use(
        monkeypatch,
        service,
        FakeAk(
            stock_zh_a_daily=ConnectionError("a"),
            stock_zh_a_hist_tx=ConnectionError("b"),
            stock_value_em=TypeError("'NoneType' object is not subscriptable"),
        ),
    )
    with pytest.raises(RuntimeError, match="所有数据源均失败"):
        service.fetch_history("600000", date(2026, 8, 1), date(2026, 8, 31))


def test_stock_history_all_empty_is_empty_not_error(monkeypatch, service):
    _use(
        monkeypatch,
        service,
        FakeAk(stock_zh_a_daily=pd.DataFrame(), stock_zh_a_hist_tx=pd.DataFrame(), stock_value_em=pd.DataFrame()),
    )
    assert service.fetch_history("600000", date(2026, 8, 1), date(2026, 8, 31)).empty


def test_invalid_code_returns_empty_without_network(monkeypatch, service):
    fake = _use(monkeypatch, service, FakeAk())
    assert service.fetch_history("abc", date(2026, 8, 1), date(2026, 8, 31)).empty
    assert fake.calls == []


def test_history_cache_serves_repeat_requests(monkeypatch, service):
    fake = _use(
        monkeypatch,
        service,
        FakeAk(stock_zh_a_daily=lambda **kw: _sina_like(DAYS, [10.0, 10.5, 11.0], [10.2, 10.8, 11.1])),
    )
    a = service.fetch_history("600519", date(2026, 8, 1), date(2026, 8, 31))
    b = service.fetch_history("600519", date(2026, 8, 4), date(2026, 8, 5))
    assert fake.calls == ["stock_zh_a_daily"]
    assert len(a) == 3 and len(b) == 2

    monkeypatch.setattr(ms, "HISTORY_CACHE_TTL_SECONDS", 0)
    service.fetch_history("600519", date(2026, 8, 1), date(2026, 8, 31))
    assert fake.calls == ["stock_zh_a_daily", "stock_zh_a_daily"]


def test_cache_refetches_when_request_starts_before_covered_range(monkeypatch, service):
    """腾讯按区间取数：缓存只覆盖到当时的起始日，更早的请求必须重拉。"""
    starts: list[str] = []

    def tx(**kw):
        starts.append(kw["start_date"])
        return pd.DataFrame({"date": DAYS, "open": [1.0] * 3, "close": [1.0] * 3, "high": [1.0] * 3, "low": [1.0] * 3})

    _use(monkeypatch, service, FakeAk(stock_zh_a_daily=pd.DataFrame(), stock_zh_a_hist_tx=tx))
    service.fetch_history("000001", date(2026, 8, 1), date(2026, 8, 31))  # 拉 2025-08-01 起（多一年）
    service.fetch_history("000001", date(2026, 3, 1), date(2026, 8, 31))  # 已覆盖
    service.fetch_history("000001", date(2025, 3, 1), date(2026, 8, 31))  # 早于覆盖起点 → 重拉
    service.fetch_history("000001", date(2025, 4, 1), date(2026, 8, 31))  # 已覆盖
    assert starts == ["20250801", "20240301"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HS300", "sh000300"),
        ("hs300", "sh000300"),
        ("沪深300", "sh000300"),
        ("000300", "sh000300"),
        ("上证指数", "sh000001"),
        ("000001", "sh000001"),
        ("399006", "sz399006"),
        ("sz399001", "sz399001"),
        ("中证500", "sh000905"),
        ("", None),
        ("abc", None),
    ],
)
def test_benchmark_symbol(raw, expected):
    assert ms.MarketDataService().benchmark_symbol(raw) == expected


def test_benchmark_uses_sina_index_and_never_stock_api(monkeypatch, service):
    seen: dict = {}

    def sina_index(**kw):
        seen.update(kw)
        return _sina_like(DAYS, [4000.0, 4010.0, 4020.0], [4005.0, 4015.0, 4025.0])

    fake = _use(monkeypatch, service, FakeAk(stock_zh_index_daily=sina_index))
    df = service.fetch_benchmark_history("HS300", date(2026, 8, 1), date(2026, 8, 31))
    assert fake.calls == ["stock_zh_index_daily"]
    assert seen == {"symbol": "sh000300"}
    assert df["开盘"].iloc[0] == 4000.0


def test_benchmark_falls_back_to_eastmoney_with_bare_code(monkeypatch, service):
    seen: dict = {}

    def em(**kw):
        seen.update(kw)
        return pd.DataFrame({"日期": DAYS, "开盘": [1.0] * 3, "收盘": [1.0] * 3, "最高": [1.0] * 3, "最低": [1.0] * 3})

    fake = _use(
        monkeypatch,
        service,
        FakeAk(
            stock_zh_index_daily=ConnectionError("x"),
            stock_zh_index_daily_tx=ConnectionError("y"),
            index_zh_a_hist=em,
        ),
    )
    df = service.fetch_benchmark_history("000300", date(2026, 8, 1), date(2026, 8, 31))
    assert fake.calls == ["stock_zh_index_daily", "stock_zh_index_daily_tx", "index_zh_a_hist"]
    assert seen["symbol"] == "000300"
    assert len(df) == 3


def test_benchmark_unknown_code_is_empty_without_network(monkeypatch, service):
    fake = _use(monkeypatch, service, FakeAk())
    assert service.fetch_benchmark_history("??", date(2026, 8, 1), date(2026, 8, 31)).empty
    assert fake.calls == []


def _fake_now(monkeypatch, hh: int, mm: int, day: date) -> None:
    fixed = datetime(day.year, day.month, day.day, hh, mm, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(ms, "datetime", SimpleNamespace(now=lambda tz=None: fixed))


def test_drops_today_bar_during_session(monkeypatch):
    today = date(2026, 8, 5)
    frame = ms._clean_daily(_sina_like(DAYS, [1.0, 1.0, 1.0], [1.0, 1.0, 1.5]))
    assert len(frame) == 3  # 当前真实时间 ≠ 2026-08-05，不裁
    _fake_now(monkeypatch, 10, 30, today)
    assert ms._drop_unfinished_today_bar(frame)["日期"].dt.date.max() == date(2026, 8, 4)
    _fake_now(monkeypatch, 15, 45, today)
    assert len(ms._drop_unfinished_today_bar(frame)) == 3


def test_no_proxy_forces_direct_without_touching_environ(monkeypatch):
    """AkShare 走直连，但环境变量里的代理必须原样保留（并发的 DeepSeek 客户端靠它）。"""
    import os

    import requests

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("AKSHARE_ACCESS_GAP_MIN", "0")
    monkeypatch.setenv("AKSHARE_ACCESS_GAP_MAX", "0")
    seen: dict = {}

    def fake_send(self, request, **kwargs):
        seen.update(kwargs)
        seen["env_inside"] = (os.environ.get("HTTPS_PROXY"), os.environ.get("NO_PROXY"))
        return "resp"

    monkeypatch.setattr(requests.Session, "send", fake_send)
    req = requests.Request("GET", "https://example.invalid/x").prepare()
    with ms._no_proxy():
        assert requests.Session().send(req, proxies={"https": "http://127.0.0.1:7890"}, verify=True) == "resp"
    assert seen["proxies"] == {} and seen["verify"] is False
    assert seen["env_inside"] == ("http://127.0.0.1:7890", "localhost")
    assert requests.Session.send is fake_send  # 退出后还原


def test_exchange_prefix():
    assert ms.exchange_prefix("600519") == "sh"
    assert ms.exchange_prefix("688981") == "sh"
    assert ms.exchange_prefix("000858") == "sz"
    assert ms.exchange_prefix("300750") == "sz"
    assert ms.exchange_prefix("830799") == "bj"
    assert ms.exchange_prefix("920118") == "bj"


def test_history_window_is_inclusive(monkeypatch, service):
    _use(
        monkeypatch,
        service,
        FakeAk(stock_zh_a_daily=lambda **kw: _sina_like(DAYS, [1.0, 2.0, 3.0], [1.0, 2.0, 3.0])),
    )
    df = service.fetch_history("600000", date(2026, 8, 4), date(2026, 8, 4))
    assert df["开盘"].tolist() == [2.0]
    assert service.fetch_history("600000", date(2026, 8, 6), date(2026, 8, 6) + timedelta(days=3)).empty
