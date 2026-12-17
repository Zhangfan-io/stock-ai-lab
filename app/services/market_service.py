"""回测用行情（个股日线 / 基准指数）与 AkShare 网络层。

个股日线 ``fetch_history``：前复权 OHLC，按顺序尝试，前一个失败或为空才用下一个：

- 新浪 ``ak.stock_zh_a_daily(symbol="sh600519", adjust="qfq")``：全历史、含真实开盘价；
- 腾讯 ``ak.stock_zh_a_hist_tx(symbol="sh600519", start_date, end_date, adjust="qfq")``；
- 东财 ``ak.stock_value_em(symbol="600519")``：**仅收盘价且不复权**（开盘价以收盘价顶替），只作兜底。

基准指数 ``fetch_benchmark_history``：

- 新浪 ``ak.stock_zh_index_daily(symbol="sh000300")``；
- 腾讯 ``ak.stock_zh_index_daily_tx(symbol="sh000300")``；
- 东财 ``ak.index_zh_a_hist(symbol="000300", period="daily", start_date, end_date)``：
  push2his 在部分网络直接断连，放最后。

复权收益包含分红送转，避免除权日被算成暴跌。送 AI 的日线也从这里取（``fetch_history_with_source``），
再由 ``stock_think_info_fetcher`` 换算成以截止日为基准的前复权。

同一代码的日线在进程内缓存 ``HISTORY_CACHE_TTL_SECONDS``：送 AI 拉数、自动 30/40/50 回测与组合净值曲线
会反复请求同一只股票，不必每次都打外网。

**给维护者与 AI**：改接口名、参数或 symbol 形态前先跑 ``scripts/test_market_akshare_integration.py``。
"""

from __future__ import annotations

import contextlib
import logging
import os
import random
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import date, datetime, timedelta
from importlib import import_module
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from app.utils import calendar_today, normalize_zh_a_stock_code_6digit, standardize_zh_a_daily_df

logger = logging.getLogger(__name__)

# 所有经 _no_proxy 的 AkShare 请求在同进程内串行（RLock），且任意两次 HTTP 调用之间
# 间隔约 AKSHARE_ACCESS_GAP_MIN～MAX 秒（默认 0.8～1.2s），与调用方实例数无关。
_akshare_net_lock = threading.RLock()
_akshare_last_release_monotonic: float = 0.0


def _akshare_enforce_idle_gap() -> None:
    """在已持有 _akshare_net_lock 的前提下：距上一次 AkShare 请求结束至少间隔随机 gap 秒。"""
    gap_lo = float(os.getenv("AKSHARE_ACCESS_GAP_MIN", "0.8"))
    gap_hi = float(os.getenv("AKSHARE_ACCESS_GAP_MAX", "1.2"))
    if gap_hi < gap_lo:
        gap_lo, gap_hi = gap_hi, gap_lo
    gap = random.uniform(gap_lo, gap_hi)
    now = time.monotonic()
    if _akshare_last_release_monotonic > 0:
        wait = _akshare_last_release_monotonic + gap - now
        if wait > 0:
            time.sleep(wait)


def _akshare_mark_request_finished() -> None:
    global _akshare_last_release_monotonic
    _akshare_last_release_monotonic = time.monotonic()


@contextlib.contextmanager
def _no_proxy():
    """AkShare 请求直连且不校验证书；RLock 串行化全进程 AkShare HTTP，并强制请求间隔。

    只在 ``requests`` 发送层改 ``proxies`` / ``verify``，**不动 os.environ**：DeepSeek 客户端（httpx）在别的线程
    按环境变量走代理，改环境变量会让它时有时无地丢掉代理。
    """
    with _akshare_net_lock:
        _akshare_enforce_idle_gap()
        import requests as _req
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        _orig_send = _req.Session.send

        def _send_direct(self, request, **kwargs):  # type: ignore[override]
            kwargs["verify"] = False
            kwargs["proxies"] = {}
            return _orig_send(self, request, **kwargs)

        _req.Session.send = _send_direct  # type: ignore[method-assign]
        try:
            yield
        finally:
            _req.Session.send = _orig_send  # type: ignore[method-assign]
            _akshare_mark_request_finished()


_EMPTY_COLUMNS = ["日期", "开盘", "收盘", "最高", "最低", "成交量"]

# 个股日线兜底源：只有收盘价、不复权。调用方据此判断能否当复权价用。
UNADJUSTED_STOCK_SOURCE = "东财估值表收盘价"

HISTORY_CACHE_TTL_SECONDS = 600
_HISTORY_CACHE_MAX = 256
# key -> (monotonic 取数时刻, 覆盖起始日, 标准化日线, 数据源名)
_history_cache: OrderedDict[tuple[str, str], tuple[float, date, pd.DataFrame, str]] = OrderedDict()
_history_cache_lock = threading.Lock()

# A 股日线收盘后才完整；盘中腾讯等源会带当天的半截 K，回测不能拿它当收盘价。
_SESSION_CLOSE_HHMM = (15, 30)


def clear_history_cache() -> None:
    with _history_cache_lock:
        _history_cache.clear()


def _empty_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=_EMPTY_COLUMNS)


def exchange_prefix(code6: str) -> str:
    """6 位 A 股代码 → 新浪/腾讯用的交易所前缀。"""
    if code6.startswith(("4", "8", "92")):
        return "bj"
    if code6.startswith(("5", "6", "9")):
        return "sh"
    return "sz"


def _drop_unfinished_today_bar(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return frame
    now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
    if (now_sh.hour, now_sh.minute) >= _SESSION_CLOSE_HHMM:
        return frame
    today = now_sh.date()
    return frame[frame["日期"].dt.date < today].reset_index(drop=True)


def _clean_daily(raw: pd.DataFrame | None) -> pd.DataFrame:
    frame = standardize_zh_a_daily_df(raw)
    if frame.empty:
        return _empty_frame()
    frame = frame.dropna(subset=["日期", "收盘"])
    frame = frame.sort_values("日期").drop_duplicates(subset=["日期"], keep="last").reset_index(drop=True)
    return _drop_unfinished_today_bar(frame)


def _slice(frame: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
    if frame.empty:
        return _empty_frame()
    lo, hi = pd.Timestamp(start).normalize(), pd.Timestamp(end).normalize()
    days = frame["日期"].dt.normalize()
    return frame[(days >= lo) & (days <= hi)].reset_index(drop=True)


class MarketDataService:
    # 值为 新浪/腾讯 指数 symbol（带交易所前缀）。
    BENCHMARK_ALIASES = {
        "HS300": "sh000300",
        "CSI300": "sh000300",
        "沪深300": "sh000300",
        "000300": "sh000300",
        "SH000300": "sh000300",
        "399300": "sz399300",
        "SZ399300": "sz399300",
        # 上证综指；勿与个股 000001 平安银行混淆
        "SSE": "sh000001",
        "上证": "sh000001",
        "上证指数": "sh000001",
        "上证综指": "sh000001",
        "SH000001": "sh000001",
        "上证50": "sh000016",
        "000016": "sh000016",
        "中证500": "sh000905",
        "CSI500": "sh000905",
        "000905": "sh000905",
        "中证1000": "sh000852",
        "CSI1000": "sh000852",
        "000852": "sh000852",
        "科创50": "sh000688",
        "000688": "sh000688",
        "深证成指": "sz399001",
        "399001": "sz399001",
        "创业板指": "sz399006",
        "399006": "sz399006",
    }

    def _get_akshare(self):
        try:
            return import_module("akshare")
        except Exception as exc:
            raise RuntimeError("akshare unavailable") from exc

    # ── 个股 ────────────────────────────────────────────────────────────────
    def fetch_history(self, stock_code: str, start: date, end: date) -> pd.DataFrame:
        """``[start, end]`` 内的前复权日线；列为 日期/开盘/收盘/最高/最低/成交量（新浪另有成交额）。所有源都失败时抛错。"""
        return self.fetch_history_with_source(stock_code, start, end)[0]

    def fetch_history_with_source(self, stock_code: str, start: date, end: date) -> tuple[pd.DataFrame, str]:
        """同 ``fetch_history``，另返回实际用上的数据源名（``UNADJUSTED_STOCK_SOURCE`` 表示未复权兜底）。"""
        try:
            code = normalize_zh_a_stock_code_6digit(stock_code)
        except ValueError:
            return _empty_frame(), ""
        frame, source = self._cached(("stock", code), start, lambda lo: self._load_stock_daily(code, lo))
        return _slice(frame, start, end), source

    def _load_stock_daily(self, code: str, lo: date) -> tuple[pd.DataFrame, date, str]:
        ak = self._get_akshare()
        sym = exchange_prefix(code) + code
        today = calendar_today()
        sources: list[tuple[str, Callable[[], pd.DataFrame], date]] = [
            ("新浪前复权", lambda: ak.stock_zh_a_daily(symbol=sym, adjust="qfq"), date.min),
            (
                "腾讯前复权",
                lambda: ak.stock_zh_a_hist_tx(
                    symbol=sym,
                    start_date=lo.strftime("%Y%m%d"),
                    end_date=(today + timedelta(days=1)).strftime("%Y%m%d"),
                    adjust="qfq",
                ),
                lo,
            ),
            # 仅收盘价、不复权：新浪/腾讯都拿不到时才用。
            (UNADJUSTED_STOCK_SOURCE, lambda: ak.stock_value_em(symbol=code), date.min),
        ]
        return self._first_non_empty(code, sources)

    # ── 基准指数 ────────────────────────────────────────────────────────────
    def benchmark_symbol(self, benchmark_code: str) -> str | None:
        """用户输入 → 带交易所前缀的指数 symbol；无法识别返回 None。

        裸 6 位代码按指数理解：``399`` 开头走深市，其余走沪市（``000001`` 是上证指数而非平安银行）。
        """
        raw = str(benchmark_code or "").strip()
        if not raw:
            return None
        alias = self.BENCHMARK_ALIASES.get(raw.upper()) or self.BENCHMARK_ALIASES.get(raw)
        if alias:
            return alias
        low = raw.lower()
        if low[:2] in ("sh", "sz", "bj") and low[2:].isdigit() and len(low) == 8:
            return low
        digits = "".join(ch for ch in raw if ch.isdigit())
        if len(digits) != 6:
            return None
        return ("sz" if digits.startswith("399") else "sh") + digits

    def fetch_benchmark_history(self, benchmark_code: str, start: date, end: date) -> pd.DataFrame:
        sym = self.benchmark_symbol(benchmark_code)
        if not sym:
            return _empty_frame()
        frame, _source = self._cached(("index", sym), start, lambda lo: self._load_index_daily(sym, lo))
        return _slice(frame, start, end)

    def _load_index_daily(self, sym: str, lo: date) -> tuple[pd.DataFrame, date, str]:
        ak = self._get_akshare()
        today = calendar_today()
        sources: list[tuple[str, Callable[[], pd.DataFrame], date]] = [
            ("新浪指数", lambda: ak.stock_zh_index_daily(symbol=sym), date.min),
            ("腾讯指数", lambda: ak.stock_zh_index_daily_tx(symbol=sym), date.min),
            (
                "东财指数",
                lambda: ak.index_zh_a_hist(
                    symbol=sym[2:],
                    period="daily",
                    start_date=lo.strftime("%Y%m%d"),
                    end_date=(today + timedelta(days=1)).strftime("%Y%m%d"),
                ),
                lo,
            ),
        ]
        return self._first_non_empty(sym, sources)

    # ── 公共 ────────────────────────────────────────────────────────────────
    @staticmethod
    def _first_non_empty(
        label: str, sources: list[tuple[str, Callable[[], pd.DataFrame], date]]
    ) -> tuple[pd.DataFrame, date, str]:
        errors: list[str] = []
        for name, call, covered_from in sources:
            try:
                with _no_proxy():
                    raw = call()
            except Exception as exc:  # 各源异常类型五花八门（断连、None 下标、JSON 解析）
                errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:120]}")
                continue
            frame = _clean_daily(raw)
            if not frame.empty:
                if errors:
                    logger.info("%s 日线改用 %s（前序失败：%s）", label, name, "；".join(errors))
                return frame, covered_from, name
            errors.append(f"{name}: 空表")
        if all(e.endswith("空表") for e in errors):
            return _empty_frame(), date.min, ""
        raise RuntimeError(f"{label} 日线所有数据源均失败 — " + "；".join(errors))

    @staticmethod
    def _cached(
        key: tuple[str, str],
        start: date,
        loader: Callable[[date], tuple[pd.DataFrame, date, str]],
    ) -> tuple[pd.DataFrame, str]:
        now = time.monotonic()
        with _history_cache_lock:
            hit = _history_cache.get(key)
            if hit is not None:
                fetched_at, covered_from, frame, source = hit
                if now - fetched_at < HISTORY_CACHE_TTL_SECONDS and covered_from <= start:
                    _history_cache.move_to_end(key)
                    return frame, source
        disk = _disk_cache_load(key, start)
        if disk is not None:
            covered_from, frame, source = disk
            _memory_put(key, covered_from, frame, source)
            return frame, source
        # 多拉一年：同一只股票不同截止日的回测也能命中缓存。
        frame, covered_from, source = loader(start - timedelta(days=365))
        if not frame.empty:
            _memory_put(key, covered_from, frame, source)
            _disk_cache_save(key, covered_from, frame, source)
        return frame, source


def _memory_put(key: tuple[str, str], covered_from: date, frame: pd.DataFrame, source: str) -> None:
    with _history_cache_lock:
        _history_cache[key] = (time.monotonic(), covered_from, frame, source)
        _history_cache.move_to_end(key)
        while len(_history_cache) > _HISTORY_CACHE_MAX:
            _history_cache.popitem(last=False)


# ── 按日磁盘缓存 ────────────────────────────────────────────────────────────
# 日线一天只变一次：同一只股票当天拉过就落盘，重启进程、反复回测都不再打外网。
# 失效规则：跨了上海自然日；或上次是 15:30 前拉的（当天 K 线还没收），现在已过 15:30。
# 前复权遇到新的除权会整体缩放历史价，但缓存不跨日，且收益率对整体缩放不敏感。
def disk_cache_enabled() -> bool:
    return (os.getenv("MARKET_DISK_CACHE", "1").strip().lower() not in {"0", "false", "no", "off"})


def _disk_cache_dir() -> Path:
    override = (os.getenv("APP_DATA_DIR") or "").strip()
    root = Path(override) if override else Path(__file__).resolve().parents[2] / "data"
    return root / "cache" / "history"


def _disk_cache_path(key: tuple[str, str]) -> Path:
    kind, sym = key
    safe = "".join(ch for ch in f"{kind}_{sym}" if ch.isalnum() or ch in "_-")
    return _disk_cache_dir() / f"{safe}.pkl"


def _after_close(ts: datetime) -> bool:
    return (ts.hour, ts.minute) >= _SESSION_CLOSE_HHMM


def _disk_cache_load(key: tuple[str, str], start: date) -> tuple[date, pd.DataFrame, str] | None:
    if not disk_cache_enabled():
        return None
    path = _disk_cache_path(key)
    if not path.exists():
        return None
    try:
        entry = pd.read_pickle(path)
        fetched = datetime.fromisoformat(entry["fetched_at"])
        covered_from, frame, source = entry["covered_from"], entry["frame"], entry["source"]
    except Exception:  # 损坏 / 旧格式：当作没缓存
        return None
    now_sh = datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    if fetched.date() != now_sh.date() or (not _after_close(fetched) and _after_close(now_sh)):
        return None
    if covered_from > start or not isinstance(frame, pd.DataFrame) or frame.empty:
        return None
    return covered_from, frame, source


def _disk_cache_save(key: tuple[str, str], covered_from: date, frame: pd.DataFrame, source: str) -> None:
    if not disk_cache_enabled():
        return
    path = _disk_cache_path(key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        now_sh = datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
        pd.to_pickle(
            {"fetched_at": now_sh.isoformat(), "covered_from": covered_from, "frame": frame, "source": source}, tmp
        )
        os.replace(tmp, path)
    except Exception:
        logger.warning("日线磁盘缓存写入失败 %s", path, exc_info=True)
