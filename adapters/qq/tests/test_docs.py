"""README 里写的东西必须真实存在——避免文档与代码漂移。

这些测试不测行为，只测「文档承诺的文件/字段/命令确实存在」。
成本低，但能挡住「改了代码忘了改文档」这类最难发现的问题。
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

REQUIRED_FILES = [
    "README.md",
    "requirements.txt",
    "pyproject.toml",
    "config.toml.example",
    "JARVIS_qq_adapter/__init__.py",
    "JARVIS_qq_adapter/config.py",
    "JARVIS_qq_adapter/onebot.py",
    "JARVIS_qq_adapter/session.py",
    "JARVIS_qq_adapter/JARVIS_client.py",
    "JARVIS_qq_adapter/dispatcher.py",
    "JARVIS_qq_adapter/server.py",
    "JARVIS_qq_adapter/main.py",
    "tests/test_onebot.py",
    "tests/test_session.py",
    "tests/test_dispatcher.py",
]


@pytest.mark.parametrize("rel", REQUIRED_FILES)
def test_required_file_exists(rel: str) -> None:
    assert (ROOT / rel).is_file(), f"缺少文件: {rel}"


def test_config_example_is_valid_toml() -> None:
    with (ROOT / "config.toml.example").open("rb") as fh:
        data = tomllib.load(fh)

    assert set(data) >= {"server", "Jarvis", "behavior", "logging"}
    assert data["server"]["port"] == 6221
    assert data["server"]["path"] == "/ws"
    assert data["Jarvis"]["timeout_seconds"] == 180
    assert data["Jarvis"]["max_retries"] == 2
    assert data["behavior"]["group_prefix"] == "/"
    assert data["behavior"]["group_respond_all"] is False
    assert data["behavior"]["max_reply_chars"] == 1500
    assert data["behavior"]["max_concurrency"] == 8


def test_config_example_keys_load_cleanly(tmp_path: Path) -> None:
    """模板必须能被 load_config 直接吃下去（token 占位符不校验）。"""
    from JARVIS_qq_adapter.config import load_config

    cfg = load_config(ROOT / "config.toml.example", env={})
    assert cfg.server.port == 6221
    assert cfg.Jarvis.timeout_seconds == 180.0


def test_requirements_lists_runtime_and_test_deps() -> None:
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    for dep in ("aiocqhttp", "aiohttp", "pytest", "pytest-asyncio"):
        assert dep in text, f"requirements.txt 缺少 {dep}"


def test_pyproject_declares_python_311() -> None:
    with (ROOT / "pyproject.toml").open("rb") as fh:
        data = tomllib.load(fh)
    assert data["project"]["requires-python"] == ">=3.11"
    assert data["tool"]["pytest"]["ini_options"]["asyncio_mode"] == "auto"


def test_readme_documents_key_sections() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    for section in (
        "与 AstrBot 共存",
        "已知限制",
        "部署到",
        "排障",
        "会话 id",
    ):
        assert section in text, f"README 缺少章节: {section}"


def test_readme_documents_napcat_fields() -> None:
    """切换说明必须点出具体字段名，否则运维不知道该改哪里。"""
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    for field in ("wsClients", "messageFormat", "accessToken", "reportSelfMessage"):
        assert field in text, f"README 未提到 NapCat 字段: {field}"


def test_readme_env_table_matches_code() -> None:
    """README 列出的环境变量必须与 config.py 的 _ENV_MAP 一致。"""
    from JARVIS_qq_adapter.config import _ENV_MAP

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for env_key in _ENV_MAP:
        assert env_key in readme, f"README 未记录环境变量 {env_key}"


def test_no_todo_markers_in_source() -> None:
    """交付要求：不许有 TODO / pass  # 待实现。"""
    pattern = re.compile(r"\bTODO\b|\bFIXME\b|待实现|pass\s*#")
    offenders = []
    for path in (ROOT / "JARVIS_qq_adapter").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        if pattern.search(text):
            offenders.append(path.name)
    assert offenders == [], f"以下文件仍有未完成标记: {offenders}"


def test_all_modules_have_docstrings() -> None:
    """中文注释是硬性要求：每个模块都要有 docstring。"""
    import importlib

    for name in (
        "config", "onebot", "session", "JARVIS_client", "dispatcher",
        "server", "main",
    ):
        mod = importlib.import_module(f"JARVIS_qq_adapter.{name}")
        assert mod.__doc__, f"{name}.py 缺少模块 docstring"
        assert len(mod.__doc__) > 100, f"{name}.py 的 docstring 太短"


def test_version_matches_pyproject() -> None:
    import JARVIS_qq_adapter

    with (ROOT / "pyproject.toml").open("rb") as fh:
        data = tomllib.load(fh)
    assert JARVIS_qq_adapter.__version__ == data["project"]["version"]
