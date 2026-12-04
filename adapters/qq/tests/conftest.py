"""pytest 全局配置。

``asyncio_mode = "auto"`` 在 pyproject.toml 里声明，所以不需要给每个 async
测试加 ``@pytest.mark.asyncio``。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 让测试能直接 import jarvis_qq_adapter（不装包也能跑）
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
