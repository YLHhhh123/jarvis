# hutao-panel

`/胡桃` 唤起的功能总览面板：内容手工维护，三种视图，官方通道单独一套渲染。

**状态：`complete`** —— 条目解析、三种视图、模糊匹配、超长裁剪、官方通道
降级渲染全部可用，**不需要任何平台动作**（只产出文本）。

## 原插件做什么

`astrbot_plugin_hutao_panel`（676 行）：

| 参数 | 视图 |
|---|---|
| `/胡桃`、`/胡桃 help`、`/胡桃 目录` | 分类目录（只列分组名与条数） |
| `/胡桃 <分类名>` | 该分类的条目详情 |
| `/胡桃 全部` | 完整清单 |

条目两种写法：一行一条带说明（`/池子  查看投稿池`）、间隔号分隔的纯命令串
（`/a · /b · /c`）。有说明时按显示宽度对齐两列。

## AstrBot 的什么机制迫使它那样实现

**`qq_official` 通道三条硬约束**，逼出整套降级渲染：

1. **被动回复窗口极窄** —— 同一 `msg_id` 只允许 5 条 / 5 分钟，超发直接
   `40034128`。所以官方通道**只允许输出一条消息**，任何分页/补发都会炸。
2. **出站 `Reply/At/Node` 被适配器丢弃** —— 只能纯 `Plain`。
3. **平台可能开了 `use_markdown`** —— markdown 会折叠连续空格，
   **靠空格对齐的列会散架**。

另外两个框架坑：

- `wakepro` 只收集 `CommandFilter.command_name`，用 `alias=` 注册的命令会被它的
  `block_prefix_llm` 拦死 → 每个别名必须独立 `@filter.command`。
- `star_handlers_registry` 只有 append 没有注销，热重载时动态注册会累积重复
  handler（一次输入回两条）→ 裸分组名快捷指令必须在导入期静态注册。

## Jarvis 里换成什么

| 原来的东西 | 现在 |
|---|---|
| `_display_width` | `display_width()`，全角 2 / 半角 1，原样保留 |
| `_parse_entries` | `parse_entries()`，有换行按行切、否则按 `·` 切 |
| `_render_entries` / `_wrap` | `render_entries()` / `wrap_tokens()` |
| `_match_sections` | `match_sections()`，返回 `(matched, status)` |
| `_clip` / `_qq_hard_clip` | `clip()` / `hard_clip()` |
| `render_category` / `render_detail` / `render_full` | 同名纯函数，吃 `PanelOptions` |
| `_qq_overview` / `_qq_detail` / `_qq_full` | `render_official_*` 三个函数 |
| `event.plain_result(...)` + `use_markdown(False)` | 只返回文本；**渲染层不做平台动作** |
| `_cfg` 逐字段读配置 | `PanelOptions.from_config()` |

**平台差异变成函数参数**，不是 `event.get_platform_name()` 分支：
`render_panel(arg, sections, options, official=True/False)`。
这条改动的意义是**渲染可测** —— 不需要造一个 `qq_official` 事件对象。

**保留的细节**：

- 官方通道的隐藏名单（`OFFICIAL_HIDDEN_TOKENS`）里那 17 条死命令，理由照抄；
- 总览逐级降样例（`OFFICIAL_OVERVIEW_CAPS = (6,4,3,2,1,0)`）；
- 详情塞不下时按**整行**取舍并说明「另有 N 条未显示」——不分页；
- 完整清单塞不下时**降级为分类总览**，绝不分页。

**新增一条自检**：`strip_alignment()` —— 把连续空格折叠。测试拿它跑官方通道
的三种输出，断言「折叠前后逐字不变」。这正好钉住「官方通道不依赖空格对齐」
这条要求。

## 平台能力

**零需求。** `requires_actions = []`。面板只产出文本，发不发、怎么发是调用方的事。

## 工具

| 工具 | 说明 |
|---|---|
| `panel_render` | 渲染（可传 `sections` 覆盖配置、`platform=qq_official` 走降级） |
| `panel_sections` | 结构化分组列表（含官方可见条数） |
| `panel_find` | 按关键词找条目（标注是否官方可见） |
| `panel_official_check` | 官方通道可用性：隐藏了哪些、总览是否超限 |
| `panel_capabilities` | 能力边界 |

## 配置

`plugin.toml` 用 TOML 的 array-of-tables 表达原 `_conf_schema.json` 的 `sections`：

```toml
[[config.sections]]
name = "娱乐互动"
entries = """
/贴表情  给引用的消息贴表情
/赞我  给自己或 @ 的人点赞
"""
```

`sections` 为空时回退到代码内的 `DEFAULT_SECTIONS`，插件不会因为没配置就空白。

## 测试

```
python -m unittest discover -s plugins/hutao-panel -p "test_*.py"
```

95 条，**全部在没有任何平台客户端的情况下跑通**。

覆盖：显示宽度 5、分组解析 8、条目解析 5、条目渲染 7、匹配 8、选项 4、
分类视图 5、详情 2、完整清单 3、裁剪 5、硬裁剪 4、官方通道 15、
统一入口 11、空格折叠 2、工具 11。

## 缺什么

没有缺口。唯一需要说的是：它**不负责发送** —— 文本交给谁、怎么发（是否关
markdown、是否单条）由调用方按平台决定。
