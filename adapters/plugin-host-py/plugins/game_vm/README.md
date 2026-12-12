# game_vm —— AI 陪玩（虚拟机）

> 由 `astrbot_plugin_game_vm` v1.0.0（1,861 行 `main.py`）移植。

## 状态：`partial`

**业务逻辑完整**：总开关时限、会话生命周期、权限闸门、观测模式解析、
13 种动作的参数规范化、键名/组合键解析、游戏注册表、视觉模型调用。
**VM 观测与输入注入全部是缺口** —— 那需要宿主的 VM 控制桥，本仓库没有。

## 原插件做什么

让 AI 跟人一起玩游戏。游戏跑在**虚拟机**里，AI 通过宿主侧控制桥观测与操作，
**全程不占用宿主机屏幕与键鼠**：

```
观测（可叠加）                     操作
· 截图 → 视觉模型转成文字战况       · ADB：tap / swipe / keyevent / text
· 截图 → 直接发到会话              · VNC：PointerEvent / KeyEvent
· 数据流 → adb logcat / guest 文件 / 命令输出
```

开关是**双重**的（默认禁止）：

1. 配置文件 `enabled=false` 兜底；管理员 `/陪玩 开关 on [分钟]` 临时开启，到点自动关；
2. 用户还要 `/陪玩 开局 <游戏>` 才能在自己会话里让 AI 操作。

视觉模型**由用户自带**：插件不内置、不代付、不默认任何模型。

## AstrBot 的什么机制迫使它那样实现

| 现象 | 原因 |
| --- | --- |
| 控制桥是独立 HTTP 服务（`tools/vm_bridge`） | AstrBot 插件不能 fork 一个 VM，只能连一个已经存在的桥。`_call()` POST 到 `<bridge_url><path>`，带 `X-Bridge-Token`，URL 列表逐个试 |
| `verify=False` | 桥常用自签证书 |
| 6 个 `FunctionTool` 子类 | AstrBot 的工具是**类**，每个都要自己写 `call()` 与 schema |
| 用户模型存 `user_models.json` | 不内置模型是硬设计：截图转文字的模型成本算在用户头上 |
| `nudge_game_tools` 是 `on_llm_request` 钩子 | AstrBot 工具全局可见，只能靠提示词限定「什么时候该用陪玩工具」 |
| 会话与用户模型在内存（`asyncio.Lock`） | 没有持久对象存储，重启即丢 |

## 换成什么

### 1. 业务逻辑全部纯化

| 模块 | 职责 |
| --- | --- |
| `SwitchState` | 配置常开 / 临时开启到期 / 关闭；`turn_on(minutes<=0)` 不能变成「现在开着」 |
| `is_user_allowed` + `gate` | 权限判定与四步闸门，**顺序固定**：开关 → 白名单 → 控制桥 → 会话 |
| `session_key` | `平台:用户`（不按 umo —— 部分平台的 umo 带会话级随机段） |
| `Session` | 开局、计数、操作台**环形缓冲**、空闲裁剪 |
| `resolve_observe_mode` | `auto` 落到游戏自己配的模式，没配就 `hybrid` |
| `normalize_key` | `enter` → `KEYCODE_ENTER`，单字符 → `KEYCODE_A`，数值/已带前缀原样 |
| `parse_combo` | `CTRL+SHIFT+S` → `{modifiers, meta: 0x1040, key: "KEYCODE_S"}` |
| `build_action` | 13 种 kind 各自的必填参数与报错文案 |
| `parse_kv_args` / `build_game` | `vm=b1 launch="am start -n com.x/.Y"`（引号包住含空格的值） |
| `preset_entry` | 5 个内置「简单游戏」预设展开 |

闸门**顺序有意义**：功能没开时该说「没开」而不是「你没权限」。
`test_switch_first` 钉住它。

`turn_on(minutes=0)` 的边界也钉住了：不能把 `until` 设成「现在」，
否则空参数等于永久开着（`test_zero_minutes_does_not_open`）。

### 2. 控制桥：协议 + 两个实现

```python
class BridgeClient(Protocol):
    def post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]: ...

HttpBridgeClient(urls, token, timeout=30)   # 生产：urllib，零第三方依赖
FakeBridge({"/vm/info": {...}})             # 测试：内存，未登记的路径返回 ok=False
```

`HttpBridgeClient` 保留原实现的**五条错误分支**：

| 情况 | 行为 |
| --- | --- |
| 401 | 抛「鉴权失败：请确认 bridge_token 与宿主 config.json 一致」（**不再试下一个 base**） |
| 403 | 抛「被控制桥拒绝：来源 IP 不在其 allow_ips 白名单内」 |
| 其它非 200 | 记 `<base> HTTP <code>`，继续试下一个 base |
| 非 JSON | 记 `<base> 响应非 JSON`，继续试下一个 base |
| 全失败 | 抛「控制桥不可达：」+ 逐条原因用 `；` 连接 |

**一处刻意的差异**：原实现用 `httpx(verify=False)` 跳过证书校验。
`urllib` 没有单次开关，要在 opener 上装不校验的 SSL context —— 这里**不做**。
跳过证书校验是全局性的安全降级，一个业务插件不该自己决定。桥用自签证书时，
正确做法是在部署侧把 CA 装进系统信任库。

### 3. 视觉模型：真调用，但不代付

`play_vision` 真的打 OpenAI 兼容的 `/chat/completions`（`urllib`）：

```json
{"model": "...", "messages": [{"role":"system",...},
  {"role":"user","content":[{"type":"text",...},
   {"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}]}],
 "max_tokens": 512, "temperature": 0.2}
```

错误逐条翻成人话（401 鉴权 / 404 地址 / 429 限流 / 5xx 服务端）。
**未登记模型 → 返回 `MODEL_HINT`，不兜底** —— 那是原插件的硬设计。

### 4. VM 动作：如实报缺

```python
execute_action("tap", {"x": 1, "y": 2})   # → PlatformCapabilityMissing("vm.adb_tap")
```

`platform_api.call` 对**未登记**的动作会先抛 `KeyError`，所以这里先查一遍
`platform_api.CATALOG`，把两种缺口分开报：

- 「动作没登记在 CATALOG」→ 宿主根本没有 VM 控制通道；
- 「已登记但客户端不支持」→ 宿主有这个动作但没实现。

两种都写成 `PlatformCapabilityMissing`，但 `detail` 不一样，指得出该补哪一层。

`play_act` 工具遇到缺口时返回结构化结果而不是抛异常（工具失败也是正常回答）：

```json
{"ok": false, "error": "platform_capability_missing",
 "kind": "tap", "action": "vm.adb_tap", "params": {"x": 1, "y": 2},
 "missing_actions": ["vm.adb_tap"], "message": "..."}
```

## 缺什么（精确列表）

| 缺的 | 动作名 | 说明 |
| --- | --- | --- |
| 虚拟机截图 | `vm.screenshot` | 宿主没有 VM 控制通道；截图来自 guest 内部或虚拟化层 |
| 控件树（uiautomator dump） | `vm.ui_dump` | 同上；`tap_text`（按文字点击）依赖它 |
| 进程列表 | `vm.proc_list` | 同上 |
| 数据流（logcat / guest 文件 / 命令输出） | `vm.datastream` | 同上 |
| ADB tap | `vm.adb_tap` | 参数规范化已实现，注入端缺失 |
| ADB swipe | `vm.adb_swipe` | 同上 |
| ADB keyevent | `vm.adb_keyevent` | 同上 |
| ADB 组合键 | `vm.adb_key_combo` | 同上（meta 位已算好） |
| ADB 长按 | `vm.adb_longpress` | 同上 |
| ADB 文本输入 | `vm.adb_text` | 同上 |
| 按文字点击 | `vm.ui_tap_text` | 依赖控件树 |
| VNC 指针事件 | `vm.vnc_pointer` | 同上 |
| 启动应用 | `vm.adb_start_app` | 同上 |
| guest 内执行命令 | `vm.guest_exec` | `launch` / `exec` 共用 |

**全部 14 个动作都不在 `platform_api.CATALOG` 里** —— 那是缺口本身，不是疏忽。
`test_vm_actions_absent_from_catalog` 断言它们确实不在，`play_capabilities`
逐条列出「缺什么 + 为什么」。

`vm_call` 工具是逃生口：控制桥配好之后可以直接 POST 任意路径（例如 `/vm/info`、
`/vm/capabilities`），不用等上面 14 个动作一个个人工接线。

## 工具

| 工具 | 用途 |
| --- | --- |
| `play_switch` | 总开关（on / off / status） |
| `play_session` | 会话（start / end / status） |
| `play_gate` | 「我现在能不能用陪玩」，带具体原因 |
| `play_observe` | 这次会怎么观测 + 缺哪些动作（不真观测） |
| `play_act` | 一次操作（参数校验 + 缺口报告） |
| `play_games` | 注册表（list / presets / add / preset / remove） |
| `play_model` | 登记视觉模型（Key 显示打码） |
| `play_vision` | 真调视觉模型转文字 |
| `play_vm_call` | 直连控制桥（逃生口） |
| `play_capabilities` | 完整度自述 |

## 配置

```toml
[config]
enabled = false                 # 总开关兜底（原插件默认 false）
default_enable_minutes = 20
require_user_session = true
session_idle_minutes = 10
console_lines = 80
allowed_users = []              # 空 = 所有人
default_vm = ""
bridge_url = ""
bridge_token = ""
bridge_timeout = 30.0
data_dir = ""

[config.vision]
enabled = true
system_prompt = "..."
max_tokens = 512
timeout = 60.0
```

`[config.vision]` 子表会被 `_load_config()` **摊平成 `vision_*` 键**，
这样代码里不用到处 `.get("vision", {}).get(...)`。测试
`test_toml_vision_subtable_flattened` 钉住这条。

## 测试

210 条。`python -m unittest plugins.game_vm.test_main`

**不发任何外部请求**：控制桥用内存 `FakeBridge`；视觉模型的成功与失败分支
都用 `mock.patch` 掉 `urllib.request.urlopen`（并断言 URL、鉴权头、请求体）。

| 分组 | 覆盖 |
| --- | --- |
| `SwitchStateTests` | 常开/临时/到期、`minutes<=0` 不开、清理、剩余时间不为负 |
| `UserAllowedTests` / `GateTests` | 管理员直通、空名单、三种 id 形态、**闸门四步顺序**、不需要会话 |
| `SessionKeyTests` / `SessionTests` | 键拼接与回退、环形缓冲、计数、空闲裁剪 |
| `ObserveModeTests` | 显式优先、auto 落游戏配置、未知值回退、游戏的 auto 被忽略 |
| `NormalizeKeyTests` / `ParseComboTests` / `ParseCoordsTests` | 命名键、单字符、已带前缀、数值透传；单键/CTRL/多修饰/named key/空；坐标三种输入形态 |
| `BuildActionTests` | **13 种 kind 全覆盖**：必填参数、缺参数报错、最小/默认时长、按钮校验、坐标字符串 |
| `ParseKvTests` / `BuildGameTests` / `PresetTests` | 引号包空格、单引号、无 pair、必填 vm、坏 observe 回退、5 个预设全展开 |
| `VisionPayloadTests` / `VisionResponseTests` / `VisionErrorTextTests` / `CallVisionTests` | 请求体形状、max_tokens 地板、响应六种坏形状、401/404/429/5xx/未知码、无 base 提示、URLError、超时、HTTPError、非 JSON、非 200、成功路径断言 URL 与鉴权头 |
| `HttpBridgeTests` | 五条错误分支全覆盖 + **URL 轮询**（第一个 500 第二个 200）+ token 头 |
| `FakeBridgeTests` | 未登记路径不假装成功、dict/callable handler、调用记录 |
| `SwitchTests` / `SessionTests` / `GateTests` | 插件层：默认关、临时开、到期、持久化；开局/结束/状态/裁剪/控制台容量/默认 vm；白名单、桥缺失、注入桥算 ready |
| `GameRegistryTests` / `UserModelTests` | 增删/预设/别名/坏 observe、持久化、坏条目过滤；打码、必填、删除、持久化 |
| `ObservePlanTests` / `ActPlanTests` | 各模式的 needed_actions、全部缺失、计划与执行分离、`execute_action` 抛缺 |
| `ToolTests` | 10 个工具闭环，含缺口报告结构、视觉成功路径、vm_call 未配置 |
| `RegistrationTests` | 10 个工具都注册、零第三方导入、无 `except: pass`、14 个动作确实不在 CATALOG |
| `ConfigTests` / `StoreTests` | 缺省、地板、垃圾值、data_dir 三态、子表摊平；原子写、坏 JSON 留档、写失败 |
