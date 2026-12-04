"""测试包。

有 ``__init__.py`` 才能用 ``from .conftest import ...``（相对导入）。
没有它的话 pytest 会把每个 test 模块当顶层模块，相对导入直接 ImportError。
"""

from __future__ import annotations
