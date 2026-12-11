# feature-toggle —— 功能开关

> 由 `astrbot_plugin_feature_toggle` v1.0.0（333 行）移植。
> 状态：**partial**。

## 原插件解决什么问题

按**插件（或聚合插件的子模块）粒度**启停功能，两个作用域：

- **全局**：所有会话都生效
- **按群**：只影响指定群，覆盖全局

默认全部开启；关闭的写进「禁用列表」。检查链是**群禁用 → 全局禁用**，任一命中
即禁用。管理员用 `/功能开关 全局|群 <功能> <on|off>` 操作，另有 WebUI 面板
（`register_web_api` 注册 GET/POST 两个端点）。

功能名推导（`extract_feature`）：

```
data.plugins.<插件>.main              -> <插件>
data.plugins.<插件>.core.<子模块>[.*] -> <插件>/<子模块>
```

存储用 AstrBot 的 `sp`：`feature_toggle.global.disabled` 与
`feature_toggle.group.<gid>.disabled`。

## AstrBot 的什么缺陷迫使它那样实现

1. **功能清单只能靠扫 handler 注册表。** `collect_features()` 遍历
   `star_handlers_registry`，读每个 handler 的 `orig_module_path`，再用
   `extract_feature` 从**模块路径字符串**里切功能名。插件没法「声明自己有哪些
   功能」—— 粒度是**模块文件**，不是业务概念。所以功能名长成
   `astrbot_plugin_entertainment/pokepro` 这种路径切片。
2. **为让人认出来，维护了一张 200 行的中文别名表。** `FEATURE_ALIASES` 把
   `astrbot_plugin_entertainment/pokepro` 映射成「戳一戳」，`match_feature` 再
   反向查表。这张表纯手工维护，插件改名就失效。
3. **开关的「生效」不在插件里，在内核。** `metadata.yaml` 明说：「为内核
   WakingCheckStage 的 feature_toggle 检查提供配置入口：被禁用的 handler 会被
   内核在唤醒阶段直接跳过。」插件只写状态，内核读状态 —— 所以必须用
   `sp.global_get/global_put`，那是内核与插件之间的唯一通道。
4. **权限靠 `require_tier(2)`。** 装不上 `builtin_commands_extension` 时退化到
   `event.is_admin()`（`_tier_fallback.py` 存在的唯一理由）。
5. **WebUI 面板靠 `context.register_web_api`** —— AstrBot 专有的注册通道。

## 在 Jarvis 里为什么可以换个做法

| | AstrBot | Jarvis |
|---|---|---|
| 功能清单来源 | `star_handlers_registry` 扫模块路径 | 扫 `plugins/` 下带清单的子目录 + 配置显式清单 |
| 功能粒度 | 模块文件（`<插件>/<子模块>`） | **插件目录**（Jarvis 的每个插件本来就是一个目录） |
| 存储 | `sp` 全局存储 | 插件目录 `state.json`（原子写 + mtime 热加载） |
| 生效方式 | 内核 WakingCheckStage 跳过 handler | 钩子 `Blocked`（只能拦整轮，见下） |
| 权限 | `require_tier(2)` / `is_admin()` | **缺失** |
| WebUI 面板 | `register_web_api` | **缺失** —— 改用工具 |

功能清单现在来自目录名，比路径切片干净：功能名就是 `wbank`、`reply-dedup`，
不存在 `astrbot_plugin_msg_enhance/wbank` 这种需要别名表翻译的东西。

`extract_feature` / `match_feature` / `FEATURE_ALIASES` 三样**原样保留**：它们
是纯函数、与 AstrBot 无关，留着的好处是「从 AstrBot 配置迁移过来的键值不用
改写」，别名表也直接可用。

## ⚠️ 缺什么（这是 partial 的三个原因）

### 1. 只能拦整轮，做不到按插件跳过

AstrBot 的内核在**执行每个 handler 之前**检查开关并 `break`，所以能精确跳过
「某一个功能」。Jarvis 的钩子只能影响**这一轮对话**要不要发生：

```rust
// orchestrator.rs：on_turn_begin 的 Blocked 直接返回，不调模型
let user_text_owned = match self.hook_turn_begin(user_text).await {
    Ok(t) => t,
    Err(reason) => { /* 不调 LLM，直接 return */ }
};
```

所以本插件能**强制**的粒度是「这一轮 AI 要不要跑」（`gate_feature`，默认 `llm`），
不是「某一个插件要不要跑」。

按插件的粒度改用**协作方式** —— 状态文件 + 公开的 `feature_enabled()`：

```python
# 别的插件里
from feature_toggle.main import is_feature_enabled   # 或由宿主提供
if not is_feature_enabled("wbank"):
    return Continue()
```

或者直接读状态文件：

```python
import json, pathlib
state = json.loads(pathlib.Path("plugins/feature-toggle/state.json").read_bytes())
if "wbank" in state["global_disabled"]:
    return Continue()
```

这需要被控插件配合，**不是强制拦截**。这一点必须说清。

### 2. 宿主不在钩子 payload 里给群号

`on_turn_begin` 的 payload 只有 `{"user_text": ...}`，`on_llm_request` 只有
`{"messages": [...], "stage": ...}`。**没有 `group_id`、没有 `session_id`、
没有发送者身份。**

所以「按群启停」这一半功能：

- 代码完整（两级检查、`set_group`、按群状态查询都在）
- 只要上层把群号放进 payload（代码里 `ctx.get("group_id")` 及 3 个备用键名），
  **立刻生效，不用改插件**
- 宿主不给，就退化成纯全局模式 —— `feature_toggle_status` 的
  `group_scoped: false` 如实报出来

### 3. 权限无法校验

原插件每条命令都挂 `require_tier(2)`（管理员）。Jarvis 的工具调用参数里没有
「谁在调」，钩子 payload 里也没有。所以写操作（`feature_toggle_set`）**没有权限门**。
部署方必须靠工具可见性（内核侧的工具白名单）控制，插件自己做不到。

## 状态文件

`plugins/feature-toggle/state.json`：

```json
{
  "global_disabled": ["llm", "wbank"],
  "group_disabled": {"123456": ["pokepro"]}
}
```

- **原子写**：先写 `.json.tmp` 再 `os.replace`，避免半截 JSON
- **mtime 热加载**：外部直接改文件即时生效，不用重启宿主 —— 这是被锁死时的
  自救通道（原插件用 `sp` 存储做不到这点）
- **容忍 BOM**（`utf-8-sig`）：Windows 记事本保存的文件也能读
- **解析失败沿用内存状态**，不清空 —— 与 `ignore_user` 的同一考虑

## 钩子

| 钩子 | priority | 作用 |
|---|---|---|
| `on_turn_begin` | 20 | `gate_hook=turn_begin` 时主拦截 |
| `on_llm_request` | 20 | `gate_hook=llm_request` 时主拦截；否则不动 |

`priority=20`：让 `cmd-guard`（5）、`reply-dedup` 的轮次标记（10）先跑 —— 它们
更便宜，且指令判定结果会影响日志措辞；但要比 `cascade-router`（60）与注入类
（100）早，省掉它们的工作。

## 工具

| 工具 | 用途 |
|---|---|
| `feature_toggle_list` | 全部功能 + 全局/本群生效状态 |
| `feature_toggle_set` | `feature` + `enable` + `scope`(global/group) + `group_id` |
| `feature_toggle_status` | 清单来源、网关配置、`group_scoped`、拦截次数、`missing[]` |

`feature_toggle_set` 的 `feature` 接受三种写法：功能名（`llm`）、插件目录名
（`wbank`）、中文别名（`戳一戳`）。未知名字**照存不报错** —— 配置里可能提前
写好还没装的功能。

## 配置（`plugin.toml` 的 `[config]`）

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `enabled` | bool | `true` | 总开关 |
| `features` | list | `[]` | 额外功能名（含 `<插件>/<子模块>` 形态），合并进清单 |
| `global_disabled` | list | `[]` | 全局禁用清单（状态文件不存在时的初值） |
| `group_disabled` | list | `[]` | 按群禁用，`群号:功能1,功能2` 一行一组 |
| `gate_hook` | str | `turn_begin` | `turn_begin` / `llm_request` / `off` |
| `gate_feature` | str | `llm` | 网关功能名，被禁用则整轮 AI 不跑 |
| `gate_reply` | str | 「这个功能当前是关闭的。」 | 拦下时给用户的话 |
| `state_path` | str | `""` | 状态文件路径，留空 = 插件目录 `state.json` |
| `log_decision` | bool | `false` | 决策日志走 stderr |

`gate_feature` 会被**自动加进功能清单** —— 它是本插件唯一能强制生效的开关，
不出现在列表里会让用户以为「关不掉 AI」。

## 原插件功能对照

| 原功能 | 本插件 |
|---|---|
| `/功能开关 列表` | `feature_toggle_list` 工具 |
| `/功能开关 全局 <功能> <on\|off>` | `feature_toggle_set` + `scope=global` |
| `/功能开关 群 <功能> <on\|off>` | `feature_toggle_set` + `scope=group` + `group_id`（代码可用，宿主缺群标识） |
| `/功能开关 群状态` | `feature_toggle_list` + `group_id` 参数 |
| WebUI GET `/feature_toggle` | `feature_toggle_list` |
| WebUI POST `/feature_toggle` | `feature_toggle_set` |
| `require_tier(2)` | **无** —— 缺用户身份 |
| `sp` 存储 | `state.json`（原子写 + 热加载，比 `sp` 多一个外部可改的能力） |
| 内核 WakingCheckStage 跳过 handler | **无** —— 只能拦整轮，按插件粒度靠协作 |

## 测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.feature-toggle.test_main -v
```

59 条，覆盖：`extract_feature` 四种路径形态（含原插件的三段式语义）、
`match_feature` 四条匹配路径 + 歧义返回 `None`、功能清单收集（扫目录 /
`plugin.json` / 下划线目录跳过 / 显式清单合并 / 缺失目录）、群配置两种形态解析、
状态存储十项（配置初值 / 持久化 / 启用移除 / 按群 / 检查链顺序 / 空群清理 /
mtime 热加载 / BOM / 坏 JSON 沿用内存 / 非对象拒绝 / 快照 / 无残留 tmp /
空名拒绝）、`pick_group_id`、网关两种位置、`group_scoped` 置位、
协作入口 `is_enabled`、`resolve` 三种输入、七个工具用例（含持久化跨实例）、
别名表 40+ 条未丢、无网络依赖。
