import json
import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

from app.branding import AUTHOR, REPO_URL


load_dotenv()

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_local_config() -> dict:
    """读取本地 ``config.local.json``（不入库；含 API Key 等敏感配置）。

    - 默认路径：项目根目录 ``config.local.json``
    - 环境变量 ``APP_CONFIG_FILE`` 可指定其他路径
    - ``APP_CONFIG_FILE=""`` 表示禁用本地配置文件（测试隔离用）
    """
    raw = os.getenv("APP_CONFIG_FILE")
    if raw is None:
        path = _PROJECT_ROOT / "config.local.json"
    elif not raw.strip():
        return {}
    else:
        path = Path(raw)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _cfg_str(cfg: dict, env_name: str, cfg_key: str, default: str) -> str:
    env_val = os.getenv(env_name)
    if env_val is not None and str(env_val).strip() != "":
        return str(env_val).strip()
    cfg_val = cfg.get(cfg_key)
    if cfg_val is not None and str(cfg_val).strip() != "":
        return str(cfg_val).strip()
    return default


class Settings:
    def __init__(self) -> None:
        cfg = _load_local_config()
        self.app_name = _cfg_str(cfg, "APP_NAME", "app_name", "AI Stock Lab")
        self.app_author = _cfg_str(cfg, "APP_AUTHOR", "app_author", AUTHOR)
        self.app_repo_url = _cfg_str(cfg, "APP_REPO_URL", "app_repo_url", REPO_URL)
        self.host = _cfg_str(cfg, "APP_HOST", "host", "127.0.0.1")
        self.port = int(_cfg_str(cfg, "APP_PORT", "port", "8000"))
        self.database_url = _cfg_str(cfg, "DATABASE_URL", "database_url", "sqlite:///./data/app.db")
        self.deepseek_api_key = _cfg_str(cfg, "DEEPSEEK_API_KEY", "deepseek_api_key", "")
        self.deepseek_base_url = _cfg_str(
            cfg, "DEEPSEEK_BASE_URL", "deepseek_base_url", "https://api.deepseek.com"
        )
        self.deepseek_model = _cfg_str(cfg, "DEEPSEEK_MODEL", "deepseek_model", "deepseek-v4-pro")
        self.request_timeout_seconds = int(
            _cfg_str(cfg, "REQUEST_TIMEOUT_SECONDS", "request_timeout_seconds", "90")
        )
        # 全进程「送 AI + 落库」线程池上限（单条分析与所有批量任务共用）。
        self.max_concurrent_analysis = max(
            1, int(_cfg_str(cfg, "MAX_CONCURRENT_ANALYSIS", "max_concurrent_analysis", "5"))
        )
        # 可同时跑的 `_run_batch` 个数（与上面独立，避免多批量 AI 并发乘积膨胀）。
        self.max_concurrent_batch_workers = max(
            1, int(_cfg_str(cfg, "MAX_CONCURRENT_BATCH_WORKERS", "max_concurrent_batch_workers", "2"))
        )
        # 批量分析上限：默认不限制；仅测试/CI 用 .env 或本地配置里的 max_batch_analyze_stocks（<=0 视为不限）。
        raw_cap = os.getenv("MAX_BATCH_ANALYZE_STOCKS")
        if raw_cap is None or str(raw_cap).strip() == "":
            raw_cap = cfg.get("max_batch_analyze_stocks")
        if raw_cap is None or str(raw_cap).strip() == "":
            self.max_batch_analyze_stocks = None
        else:
            n = int(str(raw_cap).strip())
            self.max_batch_analyze_stocks = None if n <= 0 else n


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
