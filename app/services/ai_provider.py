from __future__ import annotations

import json
import logging
import os
import threading

from openai import OpenAI

from app.config import get_settings
from app.utils import SIGNAL_BUY_MIN_SCORE, SIGNAL_HOLD_MIN_SCORE, sanitize_for_json

logger = logging.getLogger(__name__)

_BUY = int(SIGNAL_BUY_MIN_SCORE)
_HOLD = int(SIGNAL_HOLD_MIN_SCORE)

AI_SYSTEM_PROMPT = (
    "你是严谨的中国A股价值投资分析师。只依据用户消息里的输入数据和日线派生行情快照。"
    "遵守无未来信息：分析截止日之后的财报、公告、行情、新闻一律当作不存在。"
    "先写短分析（建议不超过 1200 字），最后输出一个 JSON 对象。"
    "JSON 必须含 signal（只能是买入、持有、卖出之一，不要用竖线拼接）、"
    "confidence（0到1的小数，不要写成 72 或 72% 或 高/中/低）、"
    "composite_score（0到100的整数）。"
    f"signal 必须与分数档一致：≥{_BUY} 买入，{_HOLD}～{_BUY - 1} 持有，<{_HOLD} 卖出。"
    "以单独一行 END_OF_REPORT 结尾。禁止照抄提示词里的示例分数。"
)

_SKIP_AI_TRUTHY = {"1", "true", "yes", "on"}

SKIP_AI_STUB_REPORT = """## 分析过程（SKIP_AI_API 本地桩，未调用模型接口）

```json
{"signal": "持有", "confidence": 0.5, "composite_score": 50, "note": "SKIP_AI_API"}
```
END_OF_REPORT
"""


def skip_ai_api_enabled() -> bool:
    """测试/本地排障：禁止向 DeepSeek 发请求以免产生费用。"""
    for key in ("SKIP_AI_API", "ANALYSIS_SKIP_AI"):
        v = (os.getenv(key) or "").strip().lower()
        if v in _SKIP_AI_TRUTHY:
            return True
    return False


class AIProvider:
    def __init__(self) -> None:
        self.settings = get_settings()
        self._client: OpenAI | None = None
        self._client_key: tuple | None = None
        self._client_lock = threading.Lock()

    def _get_client(self) -> OpenAI:
        """复用同一个客户端（线程安全、保持连接）；首次调用时才建，缺密钥的测试/初始化不受影响。"""
        s = self.settings
        key = (s.deepseek_api_key, s.deepseek_base_url, s.request_timeout_seconds)
        with self._client_lock:
            if self._client is None or self._client_key != key:
                # 客户端自带 timeout，不改进程全局 socket.setdefaulttimeout（与 AkShare 的 8s 默认超时互不踩踏）。
                self._client = OpenAI(api_key=key[0], base_url=key[1], timeout=key[2])
                self._client_key = key
            return self._client

    def generate_report(
        self,
        prompt: str,
        market_context: dict,
        model_name: str,
        temperature: float,
        top_p: float,
        max_tokens: int,
        web_search: bool,
        deep_think: bool,
    ) -> str:
        if skip_ai_api_enabled():
            logger.warning("SKIP_AI_API 已启用，跳过 DeepSeek 请求（返回本地桩文本）")
            return SKIP_AI_STUB_REPORT

        if not (self.settings.deepseek_api_key or "").strip():
            raise RuntimeError("未配置 DEEPSEEK_API_KEY，无法调用 DeepSeek。请在 .env 中设置有效密钥。")

        client = self._get_client()
        user_content = prompt
        if market_context:
            safe = sanitize_for_json(market_context)
            snap = json.dumps(safe, ensure_ascii=False)
            user_content = (
                f"{prompt}\n\n---\n【日线派生行情快照】"
                "（技术指标、近10日 OHLCV、东财个股信息字段；与生成本段使用的日线一致，"
                "可与上文「行情结构化摘要」交叉校验。字段为空表示接口未返回或清洗后不可用。）\n"
                f"{snap}"
            )

        messages = [
            {
                "role": "system",
                "content": AI_SYSTEM_PROMPT,
            },
            {"role": "user", "content": user_content},
        ]
        extra_body: dict = {}
        if web_search:
            extra_body["web_search"] = True
        if deep_think:
            extra_body["deep_think"] = True

        request_args = {
            "model": model_name or self.settings.deepseek_model,
            "temperature": temperature,
            "top_p": top_p,
            "max_tokens": max_tokens,
            "messages": messages,
        }
        if extra_body:
            request_args["extra_body"] = extra_body

        response = client.chat.completions.create(**request_args)
        return response.choices[0].message.content or ""
