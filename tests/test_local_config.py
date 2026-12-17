"""Local config file (config.local.json) loading and precedence tests."""

from __future__ import annotations

import json

from app.config import Settings


def test_local_config_file_supplies_key_and_defaults(tmp_path, monkeypatch):
    cfg = tmp_path / "config.local.json"
    cfg.write_text(
        json.dumps(
            {
                "deepseek_api_key": "sk-from-local-cfg",
                "deepseek_base_url": "https://example.invalid/v1",
                "deepseek_model": "local-model",
                "max_concurrent_analysis": 3,
                "request_timeout_seconds": 123,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("APP_CONFIG_FILE", str(cfg))
    for name in (
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_BASE_URL",
        "DEEPSEEK_MODEL",
        "MAX_CONCURRENT_ANALYSIS",
        "REQUEST_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)

    s = Settings()
    assert s.deepseek_api_key == "sk-from-local-cfg"
    assert s.deepseek_base_url == "https://example.invalid/v1"
    assert s.deepseek_model == "local-model"
    assert s.max_concurrent_analysis == 3
    assert s.request_timeout_seconds == 123


def test_env_var_overrides_local_config(tmp_path, monkeypatch):
    cfg = tmp_path / "config.local.json"
    cfg.write_text(json.dumps({"deepseek_api_key": "sk-local"}), encoding="utf-8")
    monkeypatch.setenv("APP_CONFIG_FILE", str(cfg))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env")
    monkeypatch.setenv("DEEPSEEK_MODEL", "env-model")
    s = Settings()
    assert s.deepseek_api_key == "sk-env"
    assert s.deepseek_model == "env-model"


def test_empty_app_config_file_disables_local_config(monkeypatch):
    monkeypatch.setenv("APP_CONFIG_FILE", "")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    s = Settings()
    assert s.deepseek_api_key == ""


def test_repo_ignores_local_secret_files():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    ignored = (root / ".gitignore").read_text(encoding="utf-8")
    for name in ("config.local.json", ".env"):
        assert name in ignored
