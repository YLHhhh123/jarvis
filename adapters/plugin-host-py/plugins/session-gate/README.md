# session-gate —— 会话闸门

> 由 `astrbot_plugin_session_gate` v1.0.0（1542 行）移植。
> 状态：**partial**（判定引擎与三层拦截完整；缺「拦别的插件」与「真静默」）。

## 一、原插件做什么

把**别的插件**限制在指定群聊 / 会话里，其余会话中那个插件完全静默。

规则以「世界书式条目」组织 —— 一组条目，每条带：

| 字段 | 含义 |
|---|---|
| `name` | 条目名（可改名，可用子串查找） |
| `enabled` | 单独开关 |
| `order` | 展示排序 |
| `mode` | `public` 公开 / `restrict` 限制 / `group` 限制组 |
| `plugins` | 作用在哪些插件上；`*` = 全部（通配兜底） |
| `groups` | 引用的会话组名（可复用、改一处全生效） |
| `sessions` | 直接写的会话（`群:123` / `私:abc` / `*` / 完整 umo） |

判定是**白名单为主**：未配置即禁用（`default_policy=deny`），并带一道
「空白名单保护」—— 严格模式下一启用条目都没有时拒绝生效，否则所有插件会在
所有会话失效。

## 二、原插件的三层拦截为什么存在

AstrBot 内核把「插件」当被分发对象：handler 注册在一张表里，按 `priority`
排序，执行每个 handler 前检查 `event.is_stopped()`。所以「让某个插件在这个群里
不工作」必须**在分发层插手**，只有三条路：

| 层 | 做法 | 依赖的内核事实 |
|---|---|---|
| L1 | 往受限插件每个 handler 的 `event_filters` **末尾**注入 `SessionGateFilter` | `waking_check` 阶段逐 filter 求值，任一 False 该 handler 不激活。**只能给原本带 filter 的 handler 注入**，否则会把「零 filter 直接跳过」变成可激活 —— 那是行为扩大 |
| L2 | 最高优先级 handler 收窄 `event.plugins_name` | `call_event_hook` **不求值 event_filters**，只用 `plugins_name` 过滤。所以 `on_llm_request` / `on_decorating_result` 那一票钩子只能这么覆盖 |
| L3 | `on_llm_request` 里从 `req.func_tool` 摘工具 | 工具集也不经 `plugins_name` 过滤，是第三条独立通路 |

另有两个补丁才能闭环：

- `_repair_submodule_names()`：内核 `get_handlers_by_event_type` 会丢弃
  `plugin.name` 为空的 handler，而子模块的 `star_map` 条目 name 为空 ——
  不补名 L2 就误伤自己人。
- 命令被拦后置 `event._has_send_oper = True`：否则内核认为「这条唤醒消息
  什么都没做」，会把命令文本当普通消息**再走一遍默认 LLM**。

## 三、移植判定的依据

`docs/plugin-port/DECISIONS.md` 把本插件列在**组 1（1500–2000 行）**、
判定 **PORT**，簇二「LLM 请求拦截 —— 全部 PORT（无淘汰）」。所以：
**移植意图，不淘汰判定逻辑**。

## 四、在 Jarvis 里怎么落

### 4.1 硬事实：Jarvis 没有插件级调度

Jarvis 的插件不是被分发的，是**内核在 4 个固定时机回调宿主进程**
（`on_turn_begin` / `on_llm_request` / `on_llm_response` / `on_turn_end`）。
没有 handler 表、没有 `stop_event`、没有 `activated_handlers`、
没有 `event_filters`、没有 `plugins_name`、没有 `req.func_tool`。

**层 1 与层 2 赖以存在的基础都不在了。** 本插件只能影响**自己**在这 4 个钩子
上的结论，无法让第三方插件的 handler 不被激活。

所以映射是「重新定位」而不是「照搬」：

| 原插件 | 本插件 |
|---|---|
| 判定单元 = (插件, 会话) | 判定单元 = **(插件, 会话)** —— 判定引擎**一行没改** |
| 拦截对象 = 别的插件 | 拦截对象 = **本轮对话**，针对 `target_plugins`（缺省 `["jarvis"]`） |
| L1 filter 注入 | `on_turn_begin` 的 `Blocked`（内核直接 return，**一次模型都不调**） |
| L2 `plugins_name` 收窄 | `on_llm_request` 的 `Blocked`（兜底：换入口进来的请求不经过 turn_begin） |
| L3 摘 `req.func_tool` | **工具层守卫**：本插件的写操作工具先过闸 |

`target_plugins = ["jarvis"]`（缺省）时，一条
`restrict jarvis 群:123` 的实际效果就是「AI 只在这个群说话」——
这正是原插件最常见的用法，而判定逻辑（三模式、通配兜底、显式优先、并集、
组复用、空白名单保护）**逐条保留**。

### 4.2 判定优先级（原样保留）

对目标 `P` 在会话 `S`：

1. 有**显式点名** `P` 的启用条目 → 只看这批
2. 没有显式条目，但有**通配 `*` 条目** → 用通配这批
3. 两批都没有 → 由 `default_policy` 决定

在这批条目上：

- 含 `public` → 放行（**最高优先**）
- 含 `restrict`/`group` 且 `S` 命中其白名单 → 放行
- 否则 → 拦

多条 `restrict`/`group` 同时命中取**并集**。

`order` 只影响展示顺序，不影响判定 —— 判定是并集语义，排序没意义。这一点与
原插件一致（原型 `_entries_for` 用 `sorted(..., key=order)` 也只为渲染）。

「通配是兜底、可被显式条目覆盖」这条要留着，否则
「先 `全开` 再单独钉住某个插件」这招收不回来。

### 4.3 三层在 Jarvis 里的实际行为

| 钩子 / 入口 | priority | 作用 |
|---|---|---|
| `on_turn_begin` | **0** | 主拦截。命中 → `Blocked`（+`silent` 意图），内核一次模型都不调 |
| `on_llm_request` | **0** | 兜底。前面的钩子可能把普通消息改写成指令形态；OpenAI 兼容层不经过 turn_begin |
| `on_turn_end` | 100 | 只记一笔。静默轮也会到这里（`spoken: false`），统计不能漏 |
| 写操作工具 | — | `_tool_guard()`：被条目**显式限制**的会话不许改规则 |

`priority=0` 的理由：权限先于一切策略。被闸门拦下的一轮连「是不是指令」
「要不要唤醒」都不该被别的插件判定。

**工具守卫刻意用 `admin_decision()` 而不是 `turn_blocked()`**：
`default_policy=deny` 说的是「未配置的**目标插件**默认禁用」，它对该不该允许
**管理员改规则**一句判断都没有。拿它当管理闸门会让严格模式下的工具全部不可用
—— 而严格模式恰恰是最需要配规则的时候。所以只有 `tier=explicit` /
`tier=wildcard` 且判定为拦时才禁写；`tier=default`（规则还没写到这里）放行。

## 五、`group_id` 降级策略（重点）

### 5.1 协议现状

`docs/PLUGIN-HOOKS.md` 写明三个入口（`/v1/chat`、stdio `ChatRequest`、
OpenAI 兼容）的请求体里都**没有群 id 字段**，`session_id` 的形状
（`qq:123456`）也无法区分「私聊对方」与「群号」，内核不猜，一律留 `None`。
v4 的「三条硬规则」第 2 条还专门钉了一句：**`group_id` 缺席 ≠ 私聊**。

### 5.2 本插件的做法

| 项 | 做法 |
|---|---|
| 会话键 | `ident.session_id`（唯一有值的身份维度） |
| 兜底键 | `payload.session_id` / `session` / `chat_id` / `group_id`（宿主哪天补上就用） |
| 缺失时 | 空串，走**保守分支**（`allow_when_identity_missing=false` 时拦下） |
| 匹配方式 | **分词**：`[:!@#|]` 切开比对令牌 |

### 5.3 两处与原型的有意差异

**差异 1：`群:123` 归一化成 `*:123`，不是 `*:GroupMessage:123`。**

原型存成 `*:GroupMessage:123`，靠 AstrBot umo 里含 `GroupMessage` 这一段。
Jarvis 的 `session_id` 是 `qq:123456` 这种形状，**没有** `GroupMessage`
这一段 —— 照搬会让分词匹配恒失败（`mtype not in tokens` 直接 return False），
表现为「条目写了却永远不命中」。所以去掉消息类型段，退化成纯令牌匹配。

代价：区分不了「群 123」与「私聊 123」。这在协议下无法弥补，因为
`session_id` 本身不带这个消息类型信息（除非适配器自己编码进去）。

**差异 2：会话匹配保留 `*:<类型>:<令牌>` 这条更严的写法。**

`session_match()` 仍然支持它（`webchat:FriendMessage:webchat!<用户名>!<uuid>`
这类 umo 需要它），只是 `normalize_spec()` 不再自动生成它。

### 5.4 降级后果（如实记录）

| 想做的事 | 能不能 |
|---|---|
| 同一平台里，群 A 与群 B 分别限制 | ✅ 只要适配器给不同 `session_id` |
| 同一个人的私聊与群聊分开处理 | ⚠️ 只有适配器把两者编码成不同 `session_id` 才行 |
| 按「群号」跨平台通杀（`群:123` 在 QQ 与 TG 同时命中） | ✅ 分词匹配 `*:123` 两条都命中 |
| 只知道群号、不知道会话 | ❌ 给不出 `session_id` 就没有输入 |

`session_gate_status.missing` 里如实列出这一条。

## 六、静默拦截：用上了，但到不了线上（已定位到具体两行）

### 6.1 代码怎么写的

所有拦截走**唯一出口** `blocked_outcome(reason, silent=True)`，它返回
`SilentBlocked`（`Blocked` 的子类，`to_json()` 带 `silent: True`）：

```python
@dataclass
class SilentBlocked(Blocked):
    silent: bool = True

    def to_json(self):
        data = {"decision": "blocked", "reason": self.reason}
        if self.silent:
            data["silent"] = True
        return data
```

已经验证过：`frames.encode_frame(v3.HookResult(outcome=SilentBlocked(...)))`
产出 `{"decision":"blocked","reason":"...","silent":true}`。

### 6.2 为什么线上收不到

协议（Rust）**已经支持**：`crates/jarvis-proto/src/plugin.rs` 的
`HookOutcome::Blocked { reason, silent }` 带 `#[serde(default)] silent: bool`，
`is_silent()` / `silent_flag()` 都在。

Python 宿主这一侧没接上，**两处**（我只读，按硬约束没改）：

1. `frames_v3.Blocked` 只有 `reason: str` 一个字段。
   实测 `Blocked(reason="x", silent=True)` → `TypeError`；
   `HookOutcome.from_json({"decision":"blocked","reason":"x","silent":true})`
   → 丢掉 `silent`。
2. `host.py` 的 `_run_hooks` 收尾**重建**结论：

   ```python
   if isinstance(result, (v3.Blocked, plugin_api.Blocked)):
       return v3.Blocked(reason=result.reason)      # ← silent 在这里被拍平
   ```

   所以即使插件返回带 `silent` 的子类，也会在这里被抹掉。

### 6.3 现在的用户可见表现

`silent=true` 拍平后 → 用 `blocked_reply`。本插件 `blocked_reply` 缺省是
**空串** → 内核那句中性文案（`（本轮已被拦下）`）。

也就是说：**现在静默降级成一句话**。

### 6.4 宿主补上之后

只需在 `frames_v3.Blocked` 加一个 `silent: bool = False` 字段、在
`from_json` 里读它、在 `_run_hooks` 里改成
`v3.Blocked(reason=result.reason, silent=getattr(result, "silent", False))`。
本插件**一个字都不用改**。

`session_gate_status.silent_supported` 报 `false`，`missing` 里写明原因。

## 七、配置（`plugin.toml` 的 `[config]`）

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `enabled` | bool | **`false`** | 总开关。与原型一致：默认关闭，必须显式打开才拦截 |
| `default_policy` | str | `deny` | 未配置插件的默认状态 |
| `guard_empty_whitelist` | bool | `true` | 空白名单保护 |
| `suppress_gated_commands` | bool | `true` | 被拦指令不再转交 AI（Jarvis 里 = 这一轮不进 LLM） |
| `target_plugins` | list | `["jarvis"]` | 闸门作用在哪些「插件」上 |
| `enforce_mode` | str | `any` | `any` = 任一被拦就拦；`all` = 全部被拦才拦 |
| `allow_when_identity_missing` | bool | `false` | 拿不到 `session_id` 时是否放行 |
| `exempt_plugins` | list | `[]` | 豁免插件（本插件自身 + `rules.json` 的 `exempt` 自动豁免） |
| `blocked_reply` | str | `""` | 拦下时的话。留空 = 内核那句中性文案 |
| `silent_block` | bool | `true` | 是否请求「一个字都不发」 |
| `state_path` | str | `rules.json` | 规则文件（相对插件目录） |
| `log_blocked` | bool | `true` | 拦截时走 stderr 记一行 |
| `debug_diag` | bool | `false` | 多打点诊断 |
| `rules_json` | str | — | **导入通道**：非空时覆盖 `rules.json`（旧文件备份为 `.bak`） |

## 八、规则文件

```json
{
  "version": 1,
  "exempt": [],
  "groups": {
    "核心群": { "name": "核心群", "sessions": ["*:1098173324"] }
  },
  "entries": [
    {
      "id": "e12345678", "name": "只在核心群开放", "enabled": true,
      "order": 10, "mode": "group",
      "plugins": ["jarvis"], "groups": ["核心群"], "sessions": []
    }
  ]
}
```

- **原子写**：临时文件 + `os.replace`，不留半截 JSON
- **按 mtime 热加载**：直接改文件即生效，不用重启
- **BOM 容忍**（`utf-8-sig`）
- **解析失败保留内存状态**——理由与原型一致：这个文件是**被锁死时的自救通道**，
  「读不动就清空」会变成「一改文件所有人被拦」
- 引用了**不存在的组**的条目会把那个组名丢掉：否则判定会静默变成
  「任何会话都不在白名单里」= 全拦，排查时看不到线索

## 九、工具

| 工具 | 用途 |
|---|---|
| `session_gate_status` | 开关、策略、目标、条目/组数、三层统计、静默是否可用、缺什么 |
| `session_gate_overview` | 本会话被拦的目标 + 命中的白名单条目 |
| `session_gate_check` | 纯判定：给定插件 + 会话，返回会不会拦、命中哪条、为什么 |
| `session_gate_entry` | 条目 CRUD：`list` / `new` / `delete` / `toggle` / `mode` / `plugins` / `bind` / `unbind` / `rename` |
| `session_gate_group` | 会话组：`list` / `new` / `add` / `remove` / `delete`（被引用时拒删） |
| `session_gate_exempt` | 豁免：`list` / `add` / `remove` |
| `session_gate_switch` | 临时启停（只改内存，重启还原） |
| `session_gate_reload` | 重读规则文件 + 重新评估空白名单保护 |
| `session_gate_open_all` | 逃生舱：加一条「全部公开」通配条目 |
| `session_gate_clear` | 清空条目与组（严格模式下自动暂停拦截） |
| `session_gate_diag` | 排障：生效条件、数量、豁免、最近判定、文件错误 |

**工具拿不到身份**：`ToolCall` 帧只有 `name` + `arguments`，没有 `ident`。
所以「当前会话」在工具里只能取**最近一次钩子看到的 `session_id`**
（`self._last_session`）。多会话并发时它可能是别人的会话，因此：

- 写操作接受显式 `session_id` 参数，优先用它；
- 返回值里带 `session_source`（`argument` / `last_hook` / `missing`）说明来源；
- 拿不到任何会话时**放行**并标明（硬拦只会把配置能力锁死）。

`targets=当前` 这条路依赖 `_last_session`。为了让它在「闸门还没生效
（严格模式尚未配条目）」时也拿得到值，`gate_turn` **先记会话再判生效条件** ——
身份是「这一轮在哪」的事实，不是策略结论。

## 十、与原插件的差异（如实记录）

| 项 | 原插件 | 本插件 |
|---|---|---|
| 拦截对象 | 别的插件的 handler / 钩子 / 工具 | **本轮对话**（`target_plugins`） |
| 拦截时机 | filter 求值期 / 钩子分发期 / 请求构造期 | `on_turn_begin` / `on_llm_request` / 工具入口 |
| 静默 | `stop_event()`，天然静默 | `Blocked.silent`（**宿主拍平中**） |
| 群维度 | `event.get_group_id()` + umo + 平台名 | 只有 `session_id`（分词匹配） |
| 权限 | `tier>=2` 或 `event.is_admin()` | **无**（载荷里没有角色，见下） |
| 热重载 | `scan_interval` 定时扫描 handler 表 | mtime 指纹，每次判定前自动 refresh |
| 指令抑制 | `_has_send_oper = True` 阻止二次 LLM | 不需要：`on_turn_begin` 的 Blocked 已经省掉整轮 |

**工具没有权限校验**：`docs/PLUGIN-HOOKS.md` 的 `ident` 里只有
`sender_id` / `group_id` / `session_id` / `platform`，**没有角色**。
所以做不到「只有管理员能改规则」。原插件靠 `tier_api.get_level()>=2`。
要恢复需要宿主在 `ident` 里补角色，或提供一个查询入口。

## 十一、测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest plugins.session-gate.test_main -v
```

88 条，六块：

1. **小工具** —— 列表清洗（八种分隔符）、模式别名、策略归一化、on/off 令牌、
   `pretty_session`、`short` 截断
2. **会话写法** —— `normalize_spec` 全部分支、WebChat uuid 压平、
   精确匹配、`*:<令牌>`、`*:<类型>:<令牌>`、空值
3. **判定引擎** —— restrict 白/黑、多条目并集、public 覆盖 restrict、
   条目开关、group 白名单、组复用跟随、缺失组被丢、public 不需会话标识、
   通配兜底、显式覆盖通配、`default_policy` 两向、空白名单保护四态、
   身份缺失两向、豁免三源、排序只影响展示、`find_entry` 三级查找
4. **持久化** —— 存/读、原子写不留 tmp、mtime 热加载、坏文件保留内存、
   BOM、非对象顶层、导入通道备份、删组被引用时拒删、重复组、
   `normalize_entry` 缺省与类型强转、配置 seed、坏 `rules_json`
5. **三层拦截** —— turn_begin 拦/放/无身份/未生效/统计、
   llm_request 独立生效、工具守卫四态（拦/放/拿不到身份/闸门未生效）、
   `last_hook` 来源、turn_end 是旁路
6. **静默出口 + 工具形状** —— `SilentBlocked` 序列化与帧编码、
   十一个工具的核心分支、清单默认值与原型一致

## 十二、缺什么（汇总）

1. **拦不了别的插件** —— 协议没有插件级调度，本插件只能影响自己的钩子结论
2. **真静默到不了线上** —— `frames_v3.Blocked` 无 `silent` 字段 +
   `host._run_hooks` 重建结论（协议已支持，宿主两行未接）
3. **`group_id` 恒为 `None`** —— 按 `session_id` 分键，`群:X` 退化成纯令牌匹配
4. **工具没有权限校验** —— `ident` 里没有角色字段
5. **工具拿不到身份** —— `ToolCall` 帧不带 `ident`，只能取最近一次钩子看到的值
