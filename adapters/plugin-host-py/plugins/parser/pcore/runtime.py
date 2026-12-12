"""模块级注册表的注入点。

# 为什么单独一个模块

``platforms/bilibili.py`` 需要「解析短链之后回到注册表再匹配」，而注册表是
``main.py`` 建好再喂给平台模块的 —— 平台模块不能反向 import ``main``（会成环）。

所以这里放一个**进程级单例 + 显式注入**：

    runtime.set_registry(reg)     # main.py 在 import 平台模块之后调
    runtime.get_registry()        # 平台模块在运行时调

与 ``plugin_api`` 的 ``use_registry`` 同一套思路：不是全局可写变量满天飞，
而是「有一个缺省值，启动时被替换一次」。测试里 ``set_registry`` 一个干净的
实例就能完全隔离。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .registry import Registry

if TYPE_CHECKING:  # pragma: no cover
    pass

_registry: Registry = Registry()


def set_registry(registry: Registry) -> Registry:
    """替换进程级注册表，返回被替换掉的那个。"""
    global _registry
    previous = _registry
    _registry = registry
    return previous


def get_registry() -> Registry:
    """取当前注册表。缺省是一个空实例（不会返回 None）。"""
    return _registry


def reset_registry() -> Registry:
    """换一个干净的空注册表。测试用。"""
    global _registry
    _registry = Registry()
    return _registry


__all__ = ["get_registry", "reset_registry", "set_registry"]
