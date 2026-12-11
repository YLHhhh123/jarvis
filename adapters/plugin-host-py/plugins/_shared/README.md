# 共享层（`_shared/`）

宿主只把**插件自己的目录**加进 `sys.path`（见 `loader.py` 的 `import_plugin_module`），
所以共享模块不能靠包路径导入。约定：

- `_shared/` 以 `_` 开头 → `loader.discover()` 跳过它，不会被当插件加载（`child.name.startswith(("_", "."))`）
- 插件在自己的 `main.py` 顶部插一行 `sys.path`，然后正常 `import`：

```python
import sys
from pathlib import Path
_SHARED = Path(__file__).resolve().parent.parent / "_shared"
if str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))

import kb_client
import plugin_config
```

| 文件 | 职责 |
|---|---|
| `kb_client.py` | Jarvis `/v1/kb/*` 七个端点的 urllib 封装 + 三类错误（`KbDisabled` / `KbError` / 正常的空结果） |
| `plugin_config.py` | 读 `plugin.toml` 的 `[config]` 表、环境变量覆盖、类型强转、插件私有数据目录 |

## 为什么错误要分三类

`kb_api.rs` 的 503 是 **`code=kb_disabled`**：路径存在、服务活着，只是配置里
`[knowledge] enabled = true` 没开，而且服务端文案里已经写了怎么开。

把它和「网络断了」「401 鉴权失败」混成一句「加载失败」，用户就会去查网络和端口 ——
方向全错。所以 `kb_client.KbDisabled` 是独立类型，插件把它渲染成
「知识库未启用：…（去开配置）」，其余 `KbError` 才报「失败」。
