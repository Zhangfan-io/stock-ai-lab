"""批量分析初筛（与行情拉取 ``market_service``、AkShare 封装独立）。

仅由 ``analysis_service`` 在送 AI 前调用；规则变更时改本文件即可，避免误触
``market_service`` / ``stock_think_info_fetcher`` 的网络与列名契约。

规则（当前）：
- 名称经 Unicode NFKC 规范化后，若含半角星号 ``*``（全角 ``＊`` 等会规范为 ``*``），或含连续字母 ``st``（不区分大小写，如 ``ST``、``St``、``sT``）：不进入 AI，记 0 分并注明未通过初筛。
- 名称含「银行」：同上。
- 名称含「水泥」「机场」「高速」「酒」之一：同上（在拉数前即可判断）。
- 仅当 **同时** PE>40 **且** PB>10 时跳过（任一不满足超标则不跳过）；缺 PE 或缺 PB 时不按该条跳过。
"""

from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PrescreenResult:
    """``reject_reason`` 非空表示应跳过 AI。"""

    reject_reason: str | None


def _to_float(v: Any) -> float | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        x = float(v)
        if math.isnan(x) or math.isinf(x):
            return None
        return x
    s = str(v).strip()
    if not s or s in ("-", "--", "—", "nan", "None"):
        return None
    s = s.replace(",", "")
    if s.endswith("%"):
        s = s[:-1].strip()
    try:
        x = float(s)
        if math.isnan(x) or math.isinf(x):
            return None
        return x
    except ValueError:
        return None


# 名称子串排除（与「银行」同类，在拉 InfoFetcher 前即可拦截）
EXCLUDED_NAME_SUBSTRINGS: tuple[str, ...] = ("水泥", "机场", "高速", "酒")


def _reject_reason_excluded_name_keywords(stock_name: str) -> str | None:
    n = unicodedata.normalize("NFKC", (stock_name or "").strip())
    for kw in EXCLUDED_NAME_SUBSTRINGS:
        if kw in n:
            return f"未通过初筛：名称含「{kw}」"
    return None


def _reject_reason_star_or_st(stock_name: str) -> str | None:
    """名称含 ``*`` 或子串 ``st``（ASCII，大小写不敏感）则返回拒因文案。"""
    n = unicodedata.normalize("NFKC", (stock_name or "").strip())
    if "*" in n:
        return "未通过初筛：名称含星号「*」"
    if "st" in n.lower():
        return "未通过初筛：名称含字母「st」（不区分大小写）"
    return None


def extract_pe_pb(basic_info: dict[str, Any] | None) -> tuple[float | None, float | None]:
    """从 InfoFetcher 的 ``basic_info`` 中取 PE（优先动态，其次 TTM）与 PB。"""
    if not basic_info:
        return None, None
    pe = _to_float(basic_info.get("市盈率-动态"))
    if pe is None:
        pe = _to_float(basic_info.get("市盈率-TTM"))
    pb = _to_float(basic_info.get("市净率"))
    return pe, pb


def prescreen_batch_stock(
    *,
    stock_name: str,
    pe: float | None,
    pb: float | None,
) -> PrescreenResult:
    """名称规则（* / st、银行、水泥·机场·高速·酒）优先；再按 PE/PB 双高估值规则。"""
    name = (stock_name or "").strip()
    star_or_st = _reject_reason_star_or_st(name)
    if star_or_st:
        return PrescreenResult(reject_reason=star_or_st)
    if "银行" in name:
        return PrescreenResult(reject_reason="未通过初筛：名称含「银行」")
    excluded_kw = _reject_reason_excluded_name_keywords(name)
    if excluded_kw:
        return PrescreenResult(reject_reason=excluded_kw)

    if pe is not None and pb is not None and pe > 40 and pb > 10:
        # 用定点小数：``:.2g`` 会把 120 写成 1.2e+02
        return PrescreenResult(reject_reason=f"未通过初筛：PE={pe:.1f}、PB={pb:.1f} 同时高于阈值（PE>40 且 PB>10）")

    return PrescreenResult(reject_reason=None)
