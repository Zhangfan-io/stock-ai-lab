from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd


def report_calendar_days_to_utc_naive_range(
    day_from: date | None,
    day_to: date | None,
    *,
    calendar_tz: str = "Asia/Shanghai",
) -> tuple[datetime | None, datetime | None]:
    """将 ``day_from``～``day_to``（含首尾日历日）视为 ``calendar_tz`` 当地自然日，换算为 naive UTC 的 ``[inclusive_lo, exclusive_hi)``。

    与 ``Report.generated_at`` 使用 ``utcnow()`` 写入的 naive UTC 时间比较，避免把浏览器里的
    ``YYYY-MM-DD`` 当成 UTC 午夜导致与中国用户理解的「当天」错位。
    """
    tz = ZoneInfo(calendar_tz)
    utc = ZoneInfo("UTC")
    inclusive_lo: datetime | None = None
    exclusive_hi: datetime | None = None
    if day_from is not None:
        inclusive_lo = datetime.combine(day_from, time.min, tzinfo=tz).astimezone(utc).replace(tzinfo=None)
    if day_to is not None:
        exclusive_hi = datetime.combine(day_to + timedelta(days=1), time.min, tzinfo=tz).astimezone(utc).replace(tzinfo=None)
    return inclusive_lo, exclusive_hi


def standardize_zh_a_daily_df(df: pd.DataFrame | None) -> pd.DataFrame:
    """将 AkShare `stock_value_em` / 旧版 `stock_zh_a_hist` 等返回列统一为：日期、开盘、收盘、最高、最低、成交量；
    源里有成交额（元）时追加一列「成交额」。

    与 `StockThinkInfoFetcher` 使用的列约定一致，避免英文列名或东财字段变更导致技术指标全空。
    估值日频表仅有收盘价时，用收盘价补齐开盘/最高/最低，便于均线与回测买入价字段。
    英文 ``amount`` 只在同时有 ``volume`` 时才当成交额（新浪）；腾讯日线只有 ``amount``，那其实是成交量（手）。
    """
    if df is None or df.empty:
        return pd.DataFrame()
    d = df.copy()
    if isinstance(d.index, pd.DatetimeIndex) and "日期" not in d.columns:
        d = d.reset_index()
        first = d.columns[0]
        if str(first).lower() in ("index", "level_0", "date") or "日期" not in d.columns:
            d = d.rename(columns={first: "日期"})

    def col(*names: str) -> str | None:
        lower_map = {str(c).strip().lower(): c for c in d.columns}
        for n in names:
            if n.lower() in lower_map:
                return lower_map[n.lower()]
        return None

    c_date = col("日期", "date", "trade_date", "数据日期")
    c_open = col("开盘", "open")
    c_close = col("收盘", "close", "当日收盘价", "收盘价")
    c_high = col("最高", "high")
    c_low = col("最低", "low")
    c_vol = col("成交量", "volume", "vol", "turnover_volume")
    c_amount = col("成交额") or (col("amount") if c_vol is not None else None)

    out = pd.DataFrame()
    if c_date is not None:
        out["日期"] = pd.to_datetime(d[c_date], errors="coerce")
    else:
        out["日期"] = pd.NaT
    for target, src, default in (
        ("开盘", c_open, float("nan")),
        ("收盘", c_close, float("nan")),
        ("最高", c_high, float("nan")),
        ("最低", c_low, float("nan")),
        ("成交量", c_vol, 0.0),
    ):
        if src is not None:
            out[target] = pd.to_numeric(d[src], errors="coerce")
        else:
            out[target] = default
    if c_amount is not None:
        out["成交额"] = pd.to_numeric(d[c_amount], errors="coerce")
    out = out.dropna(subset=["日期"], how="all")
    if not out.empty and "收盘" in out.columns:
        close = pd.to_numeric(out["收盘"], errors="coerce")
        for col in ("开盘", "最高", "最低"):
            if col not in out.columns:
                continue
            s = pd.to_numeric(out[col], errors="coerce")
            out[col] = s.where(s.notna(), close)
    return out


def normalize_zh_a_stock_code_6digit(raw: str) -> str:
    """东财 / AkShare A 股接口常用 6 位数字代码；去掉 sh/sz/bj 前缀并 zfill(6)。

    与 AkShare 接口约定一致（6 位 symbol、无 sh/sz 前缀），参见
    https://akshare.akfamily.xyz/introduction.html

    Excel / pandas 常把代码写成 ``600519.0``；先去掉末尾 ``.0``，避免抽出 ``6005190`` 再截成 ``005190``。
    """
    s = str(raw or "").strip().lower()
    for pref in ("sh", "sz", "bj"):
        if s.startswith(pref) and len(s) > len(pref):
            s = s[len(pref) :]
            break
    if re.fullmatch(r"\d+\.0+", s):
        s = s.split(".", 1)[0]
    digits = "".join(ch for ch in s if ch.isdigit())
    if not digits:
        raise ValueError(f"无效股票代码（无法解析为数字）: {raw!r}")
    if len(digits) > 6:
        digits = digits[-6:]
    return digits.zfill(6)


def dataframe_column_ci(frame: pd.DataFrame, *candidates: str) -> str | None:
    """在 DataFrame 列名中按不区分大小写匹配第一个存在的候选名。"""
    lower = {str(c).strip().lower(): c for c in frame.columns}
    for cand in candidates:
        if cand.lower() in lower:
            return lower[cand.lower()]
    return None


def sanitize_for_json(obj: object) -> object:
    """递归去除 NaN/Inf、时间戳转 ISO，便于写入 JSON 或拼进 LLM 上下文（避免非法 JSON token）。"""
    if obj is None:
        return None
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, dict):
        return {str(k): sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_for_json(x) for x in obj]
    if isinstance(obj, (datetime, pd.Timestamp)):
        if isinstance(obj, pd.Timestamp):
            if pd.isna(obj):
                return None
            return obj.to_pydatetime().isoformat(sep=" ", timespec="seconds")
        return obj.isoformat(sep=" ", timespec="seconds")
    if isinstance(obj, (int, str, bool)):
        return obj
    try:
        if bool(pd.isna(obj)):
            return None
    except Exception:
        pass
    return str(obj)


SIGNAL_ALIASES = {
    "buy": "买入",
    "bullish": "买入",
    "增持": "买入",
    "买入": "买入",
    "sell": "卖出",
    "bearish": "卖出",
    "减持": "卖出",
    "卖出": "卖出",
    "hold": "持有",
    "neutral": "持有",
    "持有": "持有",
    "观望": "持有",
}

_CANONICAL_SIGNALS = frozenset(SIGNAL_ALIASES.values())

# 与默认提示词、系统消息同一套档。改这里必须同步改模板文案（有单测锁）。
SIGNAL_BUY_MIN_SCORE = 65.0
SIGNAL_HOLD_MIN_SCORE = 45.0


def canonicalize_signal(raw: object) -> str | None:
    """只接受能映射到 买入/持有/卖出 的值；占位符（含 | 或 或）视为无效。"""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or "|" in s or "或" in s or "/" in s:
        return None
    mapped = SIGNAL_ALIASES.get(s.lower()) or SIGNAL_ALIASES.get(s)
    if mapped in _CANONICAL_SIGNALS:
        return mapped
    return None


def signal_from_composite_score(score: object) -> str | None:
    """用综合分推断信号。布尔值不当分数；无法解析则返回 None。"""
    if score is None or isinstance(score, bool):
        return None
    if isinstance(score, str):
        s = score.strip().rstrip("%").strip()
        if not s:
            return None
        try:
            fv = float(s)
        except ValueError:
            return None
    elif isinstance(score, (int, float)):
        fv = float(score)
    else:
        return None
    if not math.isfinite(fv):
        return None
    if fv >= SIGNAL_BUY_MIN_SCORE:
        return "买入"
    if fv >= SIGNAL_HOLD_MIN_SCORE:
        return "持有"
    return "卖出"


def is_signal_score_mismatch(signal: object, composite_score: object, *, payload: Mapping | None = None) -> bool:
    """口头信号与分数档不一致。旧报告可能没打 ``_signal_score_mismatch`` 戳，仍按分数重算。"""
    scored = signal_from_composite_score(composite_score)
    if isinstance(signal, str) and signal and scored and signal != scored:
        return True
    if isinstance(payload, Mapping) and payload.get("_signal_score_mismatch"):
        return True
    return False


def is_scorecard_buy(signal: object, composite_score: object) -> bool:
    """成绩单/「仅勾选买入」：口头买入且分数档也对；无分数则只信 signal。"""
    if signal != "买入":
        return False
    scored = signal_from_composite_score(composite_score)
    if scored is None:
        return True
    return scored == "买入"


AI_CONFIDENCE_ALIASES = {
    "高": 0.85,
    "中": 0.55,
    "低": 0.25,
    "high": 0.85,
    "medium": 0.55,
    "mid": 0.55,
    "low": 0.25,
}


def utcnow() -> datetime:
    """Naive UTC（无 tzinfo），与 SQLite DateTime 列一致。不用已弃用的 ``datetime.utcnow``。"""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def calendar_today(*, calendar_tz: str = "Asia/Shanghai") -> date:
    """A 股自然日（默认上海）。不要用 naive UTC 的 ``date()``，也不要用本机 ``datetime.now()``。"""
    return datetime.now(ZoneInfo(calendar_tz)).date()


def _slice_balanced_json_object(s: str, open_brace: int) -> str | None:
    """从 ``open_brace`` 处的 ``{`` 起截取最短平衡花括号片段，字符串内遵守 ``\\`` 与 ``"`` 规则（与 JSON 一致）。"""
    n = len(s)
    if open_brace < 0 or open_brace >= n or s[open_brace] != "{":
        return None
    depth = 0
    i = open_brace
    in_string = False
    esc = False
    while i < n:
        ch = s[i]
        if in_string:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return s[open_brace : i + 1]
        i += 1
    return None


def _json_looks_like_score_payload(blob: str) -> bool:
    """全文扫描时过滤掉正文里无关的 ``{...}`` 碎片。"""
    if len(blob) < 8:
        return False
    lowered = blob.lower()
    if "composite_score" in lowered:
        return True
    if "symbol" in lowered and ("reason" in lowered or "ai_confidence" in lowered):
        return True
    if "综合分" in blob or "综合评分" in blob:
        return True
    return False


def _repair_llm_json_quotes_and_trailing_commas(raw: str) -> str:
    """常见 LLM 非严格 JSON：弯引号、行尾多余逗号。"""
    s = raw.strip()
    s = s.translate(
        str.maketrans(
            {
                "\u201c": '"',
                "\u201d": '"',
                "\u2018": "'",
                "\u2019": "'",
            }
        )
    )
    # 仅在对象/数组闭合前的尾随逗号（不处理字符串内的复杂情况，多数模型错在尾部）
    s = re.sub(r",(\s*[\]}])", r"\1", s)
    return s


def _json_loads_lenient_dict(candidate: str) -> dict | None:
    """先严格 ``json.loads``，失败则做一次轻量修复再试。"""
    candidate = candidate.strip()
    if not candidate.startswith("{"):
        return None
    for variant in (candidate, _repair_llm_json_quotes_and_trailing_commas(candidate)):
        try:
            parsed = json.loads(variant)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            continue
    return None


def _iter_json_object_candidates(text: str) -> list[str]:
    """按优先级收集待解析的 JSON 对象字符串：代码块内优先，其次全文平衡切片（带过滤）。"""
    items: list[tuple[int, int, str]] = []  # (priority, -doc_offset, blob) 数值越小越优先

    def add(priority: int, doc_offset: int, blob: str | None) -> None:
        if not blob or len(blob) < 4:
            return
        items.append((priority, -doc_offset, blob))

    idx = 0
    while idx < len(text):
        m = re.search(r"```(?:json)?\s*", text[idx:], flags=re.IGNORECASE)
        if not m:
            break
        seg_start = idx + m.end()
        close = text.find("```", seg_start)
        if close == -1:
            seg = text[seg_start:]
            eor = seg.find("END_OF_REPORT")
            if eor != -1:
                seg = seg[:eor]
            seg = seg.strip()
            j = 0
            while True:
                j = seg.find("{", j)
                if j == -1:
                    break
                sl = _slice_balanced_json_object(seg, j)
                if sl is None:
                    j += 1
                    continue
                add(0, seg_start + j, sl)
                j += max(1, len(sl))
            break
        seg = text[seg_start:close].strip()
        j = 0
        while True:
            j = seg.find("{", j)
            if j == -1:
                break
            sl = _slice_balanced_json_object(seg, j)
            if sl is None:
                j += 1
                continue
            add(0, seg_start + j, sl)
            j += max(1, len(sl))
        idx = close + 3

    j = 0
    while True:
        j = text.find("{", j)
        if j == -1:
            break
        sl = _slice_balanced_json_object(text, j)
        if sl is None:
            j += 1
            continue
        if _json_looks_like_score_payload(sl):
            add(1, j, sl)
        j += max(1, len(sl))

    items.sort(key=lambda t: (t[0], t[1]))
    out: list[str] = []
    seen: set[str] = set()
    for _, _, blob in items:
        if blob in seen:
            continue
        seen.add(blob)
        out.append(blob)
    return out


def _json_candidate_strings_try_phases(text: str) -> list[str]:
    """先原始文本，再弯引号/尾随逗号修复后的文本各扫一遍（修复后花括号才能平衡）。"""
    seen: set[str] = set()
    ordered: list[str] = []
    for phase in (text, _repair_llm_json_quotes_and_trailing_commas(text)):
        for blob in _iter_json_object_candidates(phase):
            if blob not in seen:
                seen.add(blob)
                ordered.append(blob)
    return ordered


_SCORE_FALLBACK_PATTERNS: tuple[tuple[str, re.RegexFlag], ...] = (
    (r'"composite_score"\s*:\s*([-+]?\d+(?:\.\d+)?)', re.IGNORECASE),
    (r"'composite_score'\s*:\s*([-+]?\d+(?:\.\d+)?)", re.IGNORECASE),
    (r"composite_score\s*[:：=]\s*([-+]?\d+(?:\.\d+)?)", re.IGNORECASE),
    (r"`composite_score`\s*[:：]\s*([-+]?\d+(?:\.\d+)?)", re.IGNORECASE),
    (r"综合评分?\s*[:：=]\s*([-+]?\d+(?:\.\d+)?)", re.IGNORECASE),
    (r"综合分\s*[:：=]\s*([-+]?\d+(?:\.\d+)?)", re.IGNORECASE),
)


_ZERO_TO_HUNDRED_AFTER = re.compile(r"\s*[-～~]\s*100")


def _is_placeholder_zero_to_hundred_span(text: str, start: int, end: int) -> bool:
    """排除 ``0-100`` / ``0～100`` 占位，避免把范围的 0 当成综合分。"""
    if _ZERO_TO_HUNDRED_AFTER.match(text[end : end + 8]):
        return True
    lo = max(0, start - 28)
    hi = min(len(text), end + 12)
    return bool(re.search(r"composite_score\s*[:：\"']\s*0\s*[-～~]\s*100", text[lo:hi], re.IGNORECASE))


def _fallback_numeric_composite_score(text: str) -> float | None:
    """JSON 失败时从正文用正则捞 ``composite_score`` / 综合分（取最后一次合理匹配）。"""
    best: tuple[int, float] | None = None  # (end_index, value)
    for pat, flags in _SCORE_FALLBACK_PATTERNS:
        for m in re.finditer(pat, text, flags):
            if _is_placeholder_zero_to_hundred_span(text, m.start(1), m.end(1)):
                continue
            raw = m.group(1).strip()
            try:
                v = float(raw)
            except ValueError:
                continue
            if not math.isfinite(v):
                continue
            if v < 0 or v > 100:
                continue
            cand = (m.end(1), v)
            if best is None or cand[0] >= best[0]:
                best = cand
    return None if best is None else best[1]


def _composite_score_value_usable(v: object) -> bool:
    if v is None:
        return False
    if isinstance(v, bool):
        return False
    if isinstance(v, (int, float)):
        fv = float(v)
        return math.isfinite(fv)
    if isinstance(v, str):
        s = v.strip().rstrip("%").strip()
        if not s or s.lower() in ("null", "none", "n/a", "na", "nan"):
            return False
        try:
            float(s)
            return True
        except ValueError:
            return False
    return False


_PROMPT_EXAMPLE_REASON_MARKERS = ("必须改写为本股理由", "一句话决策理由")
_PROMPT_EXAMPLE_SIGNAL = "持有"
_PROMPT_EXAMPLE_SCORE = 55.0
_PROMPT_EXAMPLE_CONF = 0.55


def _payload_is_prompt_schema_example(payload: dict) -> bool:
    """默认提示词里的结构样例，不是对本股的结论。"""
    reason = payload.get("reason")
    if isinstance(reason, str) and any(m in reason for m in _PROMPT_EXAMPLE_REASON_MARKERS):
        return True
    sig = payload.get("signal")
    score = payload.get("composite_score")
    conf = payload.get("confidence")
    reason_blank = not isinstance(reason, str) or not reason.strip()
    try:
        score_n = float(score) if score is not None and not isinstance(score, bool) else None
        conf_n = float(conf) if isinstance(conf, (int, float)) and not isinstance(conf, bool) else None
    except (TypeError, ValueError):
        return False
    return (
        sig == _PROMPT_EXAMPLE_SIGNAL
        and score_n == _PROMPT_EXAMPLE_SCORE
        and conf_n == _PROMPT_EXAMPLE_CONF
        and reason_blank
    )


def _coerce_confidence(value: object) -> float | None:
    """把模型输出的置信度收成 0～1。72 / 72% / 「高」都能认；非法占位返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fv = float(value)
        if not math.isfinite(fv) or fv < 0 or fv > 100:
            return None
        if fv > 1.0:
            return round(fv / 100.0, 4)
        return fv
    if isinstance(value, str):
        s = value.strip()
        if not s or "|" in s or "或" in s:
            return None
        if re.fullmatch(r"0\s*[-～~]\s*1(?:\.0+)?", s):
            return None
        alias = AI_CONFIDENCE_ALIASES.get(s) or AI_CONFIDENCE_ALIASES.get(s.lower())
        if alias is not None:
            return alias
        return _parse_confidence_number(s)
    return None


def parse_signal_payload(text: str) -> tuple[str | None, float | None, dict]:
    payload: dict | None = None
    skipped_example_blobs: list[str] = []
    for candidate in _json_candidate_strings_try_phases(text):
        parsed = _json_loads_lenient_dict(candidate)
        if not parsed:
            continue
        if _payload_is_prompt_schema_example(parsed):
            skipped_example_blobs.append(candidate)
            continue
        payload = parsed
        break
    if payload is None:
        payload = {}

    text_for_fallback = text
    for blob in skipped_example_blobs:
        text_for_fallback = text_for_fallback.replace(blob, " ", 1)
    fb_score = _fallback_numeric_composite_score(text_for_fallback)
    if fb_score is not None and not _composite_score_value_usable(payload.get("composite_score")):
        payload = {**payload, "composite_score": int(fb_score) if fb_score == int(fb_score) else fb_score}

    signal = None
    confidence = None
    cs = payload.get("composite_score") if payload else None

    if payload:
        explicit_signal = payload.get("signal")
        if isinstance(explicit_signal, str):
            signal = canonicalize_signal(explicit_signal)
        if signal is None:
            signal = signal_from_composite_score(cs)

        for key in ("confidence", "ai_confidence", "置信度", "confidence_score"):
            confidence = _coerce_confidence(payload.get(key))
            if confidence is not None:
                break

    for key in ("交易信号", "recommendation", "action"):
        if signal:
            break
        value = payload.get(key) if payload else None
        if isinstance(value, str):
            signal = canonicalize_signal(value)
            break

    if signal is None:
        signal_match = re.search(r"(交易信号|signal|建议)\s*[:：]\s*(买入|卖出|持有|buy|sell|hold|bullish|bearish|neutral)", text, re.IGNORECASE)
        if signal_match:
            raw_signal = signal_match.group(2)
            signal = canonicalize_signal(raw_signal)

    if signal is None:
        natural_patterns = [
            (r"建议[^。\n]{0,20}(买入|增持)", "买入"),
            (r"建议[^。\n]{0,20}(卖出|减持)", "卖出"),
            (r"建议[^。\n]{0,20}(持有|观望)", "持有"),
        ]
        for pattern, mapped in natural_patterns:
            if re.search(pattern, text):
                signal = mapped
                break

    if confidence is None:
        confidence_match = re.search(r"(confidence|置信度)\s*[:：]\s*([0-9]+(?:\.[0-9]+)?%?)", text, re.IGNORECASE)
        if confidence_match:
            after = text[confidence_match.end(2) : confidence_match.end(2) + 8]
            if not re.match(r"\s*[-～~]\s*1(?:\.0+)?(?:\D|$)", after):
                confidence = _parse_confidence_number(confidence_match.group(2))

    if payload:
        if is_signal_score_mismatch(signal, payload.get("composite_score")):
            payload["_signal_score_mismatch"] = True
            payload["_signal_from_score"] = signal_from_composite_score(payload.get("composite_score"))

    if confidence is not None:
        confidence = max(0.0, min(1.0, float(confidence)))
    return signal, confidence, payload


def _parse_confidence_number(raw: str) -> float | None:
    try:
        value = raw.strip()
        if value.endswith("%"):
            return float(value[:-1]) / 100
        number = float(value)
        return number / 100 if number > 1 else number
    except Exception:
        return None


def compute_technical_snapshot(df: pd.DataFrame) -> dict:
    frame = df.copy()
    frame["收盘"] = pd.to_numeric(frame["收盘"], errors="coerce")
    frame["开盘"] = pd.to_numeric(frame["开盘"], errors="coerce")
    frame["最高"] = pd.to_numeric(frame["最高"], errors="coerce")
    frame["最低"] = pd.to_numeric(frame["最低"], errors="coerce")
    frame["成交量"] = pd.to_numeric(frame["成交量"], errors="coerce")
    frame = frame.dropna(subset=["收盘", "开盘"]).reset_index(drop=True)

    if frame.empty:
        return {}

    for period in (5, 20, 60):
        frame[f"ma{period}"] = frame["收盘"].rolling(period).mean()

    latest = frame.iloc[-1]
    # 东财估值表没有成交量（全 0）：给 null，别让模型读成「零成交」。
    has_volume = bool((frame["成交量"].fillna(0) > 0).any())
    result = {
        "latest_close": round(float(latest["收盘"]), 2),
        "latest_open": round(float(latest["开盘"]), 2),
        "latest_high": round(float(latest["最高"]), 2),
        "latest_low": round(float(latest["最低"]), 2),
        "latest_volume": _rounded(latest["成交量"], 0) if has_volume else None,
        "ma5": _rounded(latest.get("ma5")),
        "ma20": _rounded(latest.get("ma20")),
        "ma60": _rounded(latest.get("ma60")),
        "return_20d": _window_return(frame, 20),
        "return_60d": _window_return(frame, 60),
        "volatility_20d": _annualized_vol(frame, 20),
        "volume_ratio_20d": _volume_ratio(frame, 20),
    }
    return result


def _rounded(value: object, ndigits: int = 4) -> float | int | None:
    """数值取整到 ``ndigits`` 位（0 位返回 int）；空值、NaN、非数返回 None。"""
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return int(round(f)) if ndigits == 0 else round(f, ndigits)


def _recent_bars(d: pd.DataFrame, n: int = 10) -> list[dict]:
    """近 n 根 K 线给模型看：日期只留日，价格 3 位小数（复权换算后的价会带十几位小数），量额取整，缺失给 null。"""
    out: list[dict] = []
    for row in d.tail(n).to_dict(orient="records"):
        bar: dict = {"日期": pd.Timestamp(row["日期"]).strftime("%Y-%m-%d")}
        for col in ("开盘", "收盘", "最高", "最低"):
            bar[col] = _rounded(row.get(col), 3)
        for col in ("成交量", "成交额"):
            if col in row:
                bar[col] = _rounded(row.get(col), 0)
        out.append(bar)
    return out


def _window_return(df: pd.DataFrame, window: int) -> float | None:
    if len(df) <= window:
        return None
    start = float(df.iloc[-window - 1]["收盘"])
    end = float(df.iloc[-1]["收盘"])
    return round((end / start - 1) * 100, 2)


def _annualized_vol(df: pd.DataFrame, window: int) -> float | None:
    if len(df) <= window:
        return None
    returns = df["收盘"].pct_change().dropna().tail(window)
    if returns.empty:
        return None
    return round(float(returns.std() * (252**0.5) * 100), 2)


def _volume_ratio(df: pd.DataFrame, window: int) -> float | None:
    if len(df) <= window:
        return None
    baseline = df["成交量"].tail(window).mean()
    if baseline == 0:
        return None
    return round(float(df.iloc[-1]["成交量"] / baseline), 2)


def build_market_context_dict(
    stock_code: str,
    stock_name: str,
    cutoff: datetime,
    *,
    daily: pd.DataFrame,
    basic_info: dict | None = None,
) -> dict:
    """由已拉取的日线生成结构化 JSON（无网络）；供分析落库与 AI 附录，与 ``market_snapshot`` 字段兼容。"""
    d = daily.copy() if daily is not None else pd.DataFrame()
    if d.empty:
        d = pd.DataFrame(columns=["日期", "开盘", "收盘", "最高", "最低", "成交量"])
    else:
        d = standardize_zh_a_daily_df(d)
        if d.empty:
            d = pd.DataFrame(columns=["日期", "开盘", "收盘", "最高", "最低", "成交量"])
    if not d.empty and "日期" in d.columns:
        cut_d = cutoff.date() if isinstance(cutoff, datetime) else cutoff
        cd = pd.Timestamp(cut_d).normalize()
        dts = pd.to_datetime(d["日期"], errors="coerce")
        d = d.loc[dts.dt.normalize() <= cd].copy()
    technical = compute_technical_snapshot(d) or {}
    info = dict(basic_info) if basic_info is not None else {}
    recent_prices = _recent_bars(d) if not d.empty else []
    warning = ""
    if not recent_prices:
        warning = "无可用日线或近10日K线为空。"
    return sanitize_for_json(
        {
            "stock_code": stock_code,
            "stock_name": stock_name,
            "cutoff": cutoff.isoformat(sep=" "),
            "basic_info": info,
            "technical": technical,
            "recent_prices": recent_prices,
            "data_source": "akshare",
            "warning": warning,
        }
    )


# 仅替换 ``{python_identifier}``，不把 ``{``/``}`` 当作 str.format 的语法（避免提示词里的 JSON 示例触发解析错误）。
_PROMPT_TEMPLATE_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")

# 提示词模板可用的占位符 → 说明（分析服务按这张表填值；前端编辑器据此列出可用占位符）。
PROMPT_PLACEHOLDERS: dict[str, str] = {
    "symbol": "股票代码 + 名称，如「600519 贵州茅台」",
    "stock_code": "6 位股票代码",
    "stock_name": "股票名称",
    "data_text": "送 AI 的行情 / 估值 / 财务 / 十大股东正文",
    "latest_data": "同 data_text（旧名，兼容老模板）",
    "cutoff_date": "分析截止日 YYYY-MM-DD",
}
# 至少要有一个，否则模型只能看到附在末尾的日线快照，看不到估值与财务。
PROMPT_DATA_PLACEHOLDERS = ("data_text", "latest_data")


def template_placeholder_names(template: str) -> list[str]:
    """模板里出现的 ``{name}`` 占位符（按首次出现顺序去重；``{{``/``}}`` 先折叠，与替换口径一致）。"""
    collapsed = _collapse_format_style_brace_escapes(template or "")
    return list(dict.fromkeys(_PROMPT_TEMPLATE_PLACEHOLDER_RE.findall(collapsed)))


def unknown_template_placeholders(template: str) -> list[str]:
    """不认识的占位符。替换时会变成空串：``{data_txt}`` 这种笔误会让模型拿不到任何数据。"""
    return [name for name in template_placeholder_names(template) if name not in PROMPT_PLACEHOLDERS]


def template_warnings(template: str) -> list[str]:
    """不阻止保存、但值得提醒的问题。"""
    names = set(template_placeholder_names(template))
    if not names.intersection(PROMPT_DATA_PLACEHOLDERS):
        return ["模板里没有 {data_text}：模型看不到估值、财务与十大股东，只能看到末尾附带的日线快照"]
    return []


def _collapse_format_style_brace_escapes(s: str) -> str:
    """与 ``str.format`` 一致：``{{`` → ``{``，``}}`` → ``}``，可反复折叠。"""
    prev: str | None = None
    while prev != s:
        prev = s
        s = s.replace("{{", "{").replace("}}", "}")
    return s


def substitute_prompt_template_placeholders(template: str, mapping: Mapping[str, str]) -> str:
    """将模板中的 ``{name}`` 替换为 ``mapping[name]``；未知占位符替换为空串。

    先折叠 ``{{``/``}}``，以兼容旧版在 ``str.format`` 下对 JSON 字面花括号的转义；再只做简单占位符替换。
    与 ``str.format`` 不同：单花括号块里若带 ``:`` / ``!`` 等一律视为字面量，不解析为 format spec。
    """

    s = _collapse_format_style_brace_escapes(template)

    def _sub(m: re.Match[str]) -> str:
        v = mapping.get(m.group(1))
        return "" if v is None else str(v)

    return _PROMPT_TEMPLATE_PLACEHOLDER_RE.sub(_sub, s)
