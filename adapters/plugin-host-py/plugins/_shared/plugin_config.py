"""插件配置读取：``plugin.toml`` 里的 ``[config]`` 表 + 环境变量覆盖。

# 为什么要这一层

宿主（``loader.py``）只读清单的六个契约定字段（``id`` / ``main`` / ``version`` /
``description`` / ``enabled`` / ``capabilities``），实例化用的是 ``record.cls()`` ——
**不带参数**。所以插件拿不到"配置对象"，得自己读自己的清单。

AstrBot 那边有 ``AstrBotConfig`` 与 ``/astrbot`` 面板：配置是内核注进来的。
Jarvis 这里没有等价物，所以约定为：

```toml
id = "dsh-memory-sync"
[config]
memories_path = "~/.dsh/memories"
interval_minutes = 15
dry_run = false
```

``[config]`` 里的键与插件代码里的 ``DEFAULTS`` 对齐；类型按 ``DEFAULTS`` 的值
强转（TOML 里写 ``"15"`` 也能当整数用）。环境变量
``JARVIS_PLUGIN_<ID>_<KEY>`` 优先级最高 —— 运维不用改文件就能覆盖单台机器的值。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping


def env_prefix(plugin_id: str) -> str:
    """``dsh-memory-sync`` → ``JARVIS_PLUGIN_DSH_MEMORY_SYNC_``。"""
    safe = "".join(ch if ch.isalnum() else "_" for ch in plugin_id).upper()
    return f"JARVIS_PLUGIN_{safe}_"


def _coerce(default: Any, raw: Any) -> Any:
    """按缺省值的类型强转。转不过去就退回缺省值 —— 配置错了不该炸插件。"""
    if isinstance(default, bool):
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        if isinstance(raw, str):
            return raw.strip().lower() in ("1", "true", "yes", "on", "y")
        return default
    if isinstance(default, int) and not isinstance(default, bool):
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return default
    if isinstance(default, float):
        try:
            return float(str(raw).strip())
        except (TypeError, ValueError):
            return default
    if isinstance(default, str):
        return "" if raw is None else str(raw)
    return raw if raw is not None else default


def read_config_table(manifest_path: Path) -> Mapping[str, Any]:
    """读清单里的 ``[config]`` 表。读不出来就当空表（插件用缺省值继续跑）。"""
    try:
        raw = manifest_path.read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 - 清单坏了由 loader 报，这里只求不炸
        return {}
    if not isinstance(data, dict):
        return {}
    table = data.get("config")
    return table if isinstance(table, dict) else {}


def load_config(
    plugin_id: str,
    defaults: Mapping[str, Any],
    *,
    manifest_path: Path | str | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """合成最终配置：缺省值 ← ``[config]`` 表 ← ``overrides`` ← 环境变量。

    ``overrides`` 是给测试与"宿主将来支持注入配置"留的口子。
    """
    resolved = dict(defaults)

    if manifest_path is not None:
        table = read_config_table(Path(manifest_path))
        for key, default in defaults.items():
            if key in table:
                resolved[key] = _coerce(default, table[key])

    if overrides:
        for key, default in defaults.items():
            if key in overrides:
                resolved[key] = _coerce(default, overrides[key])

    prefix = env_prefix(plugin_id)
    for key, default in defaults.items():
        env_key = prefix + key.upper()
        raw = os.environ.get(env_key)
        if raw is not None:
            resolved[key] = _coerce(default, raw)

    return resolved


def default_manifest_path(main_file: str) -> Path:
    """``main.py`` 的同目录 ``plugin.toml``。"""
    return Path(main_file).resolve().parent / "plugin.toml"


def state_dir(plugin_id: str, *, base: str | Path | None = None) -> Path:
    """插件的私有可写目录。

    缺省放在插件目录的 ``var/`` 下：插件目录是宿主扫描的目录，写在这里
    不需要额外的权限假设。``base`` 可覆盖（测试与"想放别处"的部署用）。
    """
    target = Path(base) if base else Path(__file__).resolve().parent.parent / plugin_id / "var"
    target.mkdir(parents=True, exist_ok=True)
    return target
