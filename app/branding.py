"""项目署名与仓库信息：统一用于界面、OpenAPI 文档和导出文本。

采用常见开源表述：项目名 + 版本 + 仓库地址 + Copyright + SPDX 许可标识。
仓库改名/迁移后 GitHub 会保留旧地址重定向；也可通过环境变量覆盖，
无需改代码：``APP_AUTHOR`` / ``APP_REPO_URL``。
"""

from __future__ import annotations

import os

AUTHOR = os.getenv("APP_AUTHOR", "zhangfan")
REPO_URL = os.getenv("APP_REPO_URL", "https://github.com/Zhangfan-io/stock-ai-lab")
PROJECT_NAME = "AI Stock Lab"
VERSION = "1.0.0"
LICENSE_ID = "MIT"
DISCLAIMER = "仅供研究与学习，不构成任何投资建议。"

BANNER_LINE = f"{PROJECT_NAME} v{VERSION} \u00b7 {REPO_URL}"
LEGAL_LINE = f"Copyright (c) 2026 {AUTHOR} \u00b7 SPDX-License-Identifier: {LICENSE_ID}"


def attribution_block() -> str:
    """追加到导出/归档文本末尾的署名块（指向仓库与作者）。"""
    return (
        "---\n"
        f"{BANNER_LINE}\n"
        f"{LEGAL_LINE}\n"
        f"{DISCLAIMER}\n"
    )


def with_attribution(text: str | None) -> str:
    """保留原文内容，在末尾追加标准署名块。"""
    body = text or ""
    if body and not body.endswith("\n"):
        body += "\n"
    if body:
        body += "\n"
    return body + attribution_block()
