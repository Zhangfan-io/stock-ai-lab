"""``python -m app [--reload]``：按 .env 的 ``APP_HOST`` / ``APP_PORT`` 启动。

等价于 ``uvicorn app.main:app --host <APP_HOST> --port <APP_PORT>``。
"""

from __future__ import annotations

import sys

import uvicorn

from app.config import get_settings


def main() -> None:
    settings = get_settings()
    uvicorn.run("app.main:app", host=settings.host, port=settings.port, reload="--reload" in sys.argv[1:])


if __name__ == "__main__":
    main()
