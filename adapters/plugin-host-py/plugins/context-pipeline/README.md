# context-pipeline —— 上下文注入管线

一个钩子，按**显式阶段表**依次驱动六个注入阶段，取代「六个插件各抢一个
`on_llm_request`、靠 `priority` 排队」。

移植自 `astrbot_plugin_context_pipeline`（1,636 行）。被它委托的六个插件按
`docs/plugin-port/DECISIONS.md` 簇一的判定是 **MERGE** —— 它们**不单独注册成插件**，
只作为本插件的阶段实现。

```
plugins/context-pipeline/
  plugin.toml      配置：各阶段开关与参数
  main.py          编排器：三个钩子 + 工具 + 兄弟模块装配
  stages.py        框架：阶段表、作用域解析、注入原语
  runtime.py       调度器：按 order 执行、每阶段独立回滚式失败隔离
  stage_impl.py    六个阶段的实现
  history.py       HistoryStore（自攒历史）
  worldbook.py     世界书引擎（条目判决 / 会话缓存 / cron / 通配符）
  compress.py      提示词压缩（纯逻辑）
  test_main.py     58 条：编排器、顺序、开关、失败隔离、工具契约
  test_stages.py   72 条：每个阶段 + 引擎层（cron / 模板 / 缓存 / 历史）
  README.md        本文
```

---

## 一、原插件解决什么问题

原先有 7 个插件各自注册 `on_llm_request`，靠 `priority` 大小排队：

| 插件 | 原 priority | 作用 |
| --- | --- | --- |
| `prompt_compress` | `-1000` | 最后跑，压缩别人注入的内容 |
| `group_context` | `-200` | 注入群内近期发言 |
| `cross_group_memory` | `-150` | 注入同一用户的跨群记录 + 互动记录 |
| `customized_active_reply_prompt` | `-100` | 主动回复时替换提示词尾部 |
| `worldbook` | 默认 `0` | 群级设定条目 |
| `LLMPerception` | 默认 `0` | 时间 / 节日 / 平台感知 |
| `self_learning` | 默认 `0` | 按群注入学到的条目 |

这套排序**隐式且脆弱**：新增插件忘了看 priority 表就插错位置；而「`prompt_compress`
必须最后跑」没有任何机制保障 —— 忘了它就会拿压缩前的文本覆盖压缩后的文本，症状是
「压缩插件装了但 token 没降」。

原插件的做法：把这套顺序变成**显式阶段表**（`stages.py` 的 `StageSpec` /
`STAGE_SPECS` / `StageRegistry`），由一个钩子按序驱动。它的 `source_plugin=` 字段
点名了被委托方。

---

## 二、阶段表

`stages.py` 的 `STAGE_SPECS`，**order 就是执行顺序**：

| order | key | 原插件 | 完成度 |
| --- | --- | --- | --- |
| 100 | `group_context` | `astrbot_plugin_group_context` (386) | complete |
| 200 | `cross_group_memory` | `astrbot_plugin_cross_group_memory` (310) | complete |
| 300 | `self_learning` | `astrbot_plugin_self_learning` (67,502) | **占位**（C 批） |
| 400 | `worldbook` | `astrbot_plugin_worldbook` (1,826) | complete |
| 500 | `llm_perception` | `astrbot_plugin_LLMPerception` (465) | partial |
| 600 | `active_reply_prompt` | `astrbot_plugin_customized_active_reply_prompt` (66) | complete |
| 900 | `prompt_compress` | `astrbot_plugin_prompt_compress` (519) | partial |

### 字段对照：原 `StageSpec` → 这里

| 原字段 | 这里 | 说明 |
| --- | --- | --- |
| `key` / `label` / `order` / `source_plugin` / `description` | 同名 | 逐字保留 |
| `enabled_default` | 同名 | 没显式配置时的缺省 |
| `hook_name` | **换成 `stages`** | 见下 |
| — | `placeholder`（新增） | 占位阶段，永远跳过 |

**为什么去掉 `hook_name`**：原插件用它表示「去目标插件实例上调哪个方法」（实测真实
方法名是 `my_custom_hook_1` / `replace_reply_prompt` / `compress_llm_request`，
只能靠探测）。MERGE 之后没有「别的插件实例」，阶段是本进程里的类，这个方法名失去了
意义。换上来的是 Jarvis 现实里真正需要的字段：`stages` —— 这个阶段认哪些 LLM 请求
阶段（`decide` / `summarize` / `summarize_internal`）。

**为什么需要 `stages`**：`on_llm_request` 一轮会被调 1–3 次。注入型阶段如果每次都跑，
同一段群聊记录会被塞两遍。所以五个注入阶段只认 `decide`，`prompt_compress` 认全部
（它幂等，且 `summarize` 的提示词里也有上一轮残留，不压就重复付费）。

### 一处结构收益

原插件的 `stages.py` 里有一段 ⚠️ 注释：

> 注入块标记：与被合并的插件保持完全一致，`prompt_compress` 依赖它们定位文本块。
> 不要随意改动，否则压缩阶段会找不到要压缩的内容。

这是靠注释维持的不变量 —— 改了没有任何东西会报错。MERGE 之后写块的
`group_context` 与压块的 `prompt_compress` 用**同一份常量**（`stages.GC_START_MARK`
等），是 import 引用，改一处两边一起变。

---

## 三、开关怎么存

`plugin.toml` 的 `[config]`，两种写法都认（原插件的两代配置在线上同时存在，
只认一种等于让老部署的开关全部失灵）：

```toml
[config]
stage_group_context = true      # 平铺（推荐，优先）

[config.stages]                 # 早期写法，仍然兼容
cross_group_memory = false
```

优先级：**平铺 > 嵌套 > `StageSpec.enabled_default`**。

宿主不给插件注入配置（`loader` 用 `record.cls()` 无参实例化），所以配置由插件自己读：
`_shared/plugin_config.py` 提供「缺省值 ← `[config]` ← 环境变量
`JARVIS_PLUGIN_CONTEXT_PIPELINE_<KEY>`」的合成。运维不改文件就能覆盖单台机器的值。

---

## 四、钩子布局

| 钩子 | priority | 干什么 |
| --- | --- | --- |
| `on_turn_begin` | 1 | 记下这轮的用户原话（`on_turn_end` 的 payload 里没有它） |
| `on_llm_request` | 1 | **编排器本体**：按阶段表跑一遍，`Modified` 回整个 `messages` |
| `on_turn_end` | 100 | 把「用户原话 + 最终回复」写进 `HistoryStore` |

`priority=1` 是现有插件里最小的一档（与 `ignore-user` 并列）。注入必须发生在
「读这些注入内容的人」之前；并列时的先后由注册顺序决定，而 `ignore-user` 命中时是
`Blocked`（短路，本钩子的改写被丢弃）—— 那种情况下顺序不影响结果。

---

## 五、失败隔离：两层

**第一层**（照抄原插件）：一个阶段抛异常 → 记 `error` → `continue`，后面照跑。

**第二层**（这里多加的）：抛异常的那个阶段**已经改到一半的 `messages` 会被回滚**。

为什么第二层必要：阶段是「拼块 → 追加 → 记水位线」这种多步操作。拼好块、追加时炸了，
或者追加成功、记水位线时炸了 —— 不回滚就会留下**半个注入块**：只有
`--- BEGIN GROUP CONTEXT ---` 没有 `--- END GROUP CONTEXT ---`。对模型是坏格式，对
`prompt_compress` 是「找不到结束标记 → 整个压缩阶段静默失效」，而日志上只看到
「group_context 出错了」。回滚把这串连锁故障堵在源头。

回滚只回滚**出错的那个阶段**，不碰别人已经写好的内容。返回 `skipped` 的阶段若也改了
`messages`，同样回滚（`skipped` 与「什么都没做」应当一致）。

回滚是「浅拷贝列表 + 逐条 dict 拷贝」：消息值全是 str，不需要深拷贝，而深拷贝在大
history 上会被每阶段一次的开销拖慢。

对应测试（`test_main.py`）：

- `test_one_stage_raises_others_still_run`
- `test_raising_stage_partial_writes_are_rolled_back`
- `test_rollback_does_not_undo_earlier_stages`
- `test_skipped_result_also_rolls_back`
- `test_wrong_return_type_is_an_error_not_a_crash`
- `test_all_stages_raising_still_returns_unchanged`

---

## 六、`group_id` 为 `null` 时的降级策略

### 现状

`docs/PLUGIN-HOOKS.md` 写得很明确：三个入口（`/v1/chat`、stdio `ChatRequest` 帧、
OpenAI 兼容）的请求体里**都没有群 id 字段**，内核一律留空且**不猜** ——
`session_id` 的形状（`qq:123456`）无法区分「私聊对方」与「群号」。

依赖 `group_id` 的是 `group_context` 与 `worldbook`。做法是**显式降级**，不是假装有值，
也不是 `try/except: pass`。

### `resolve_scope` 的分桶决策

| 条件 | `kind` | `key` | 语义 | `degraded` |
| --- | --- | --- | --- | --- |
| 有 `group_id` | `group` | `group:<gid>` | 这个群 | `False` |
| 有 `session_id` | `session` | `session:<sid>` | **这个会话** | `True` |
| 只有 `sender_id` | `sender` | `user:<uid>` | 这个人看到的所有对话 | `True` |
| 全空 | `none` | `""` | 无法分桶 | `True` |

`kind=none` 时**不是**降级到「全局一个桶」—— 依赖历史/群设定的阶段据此跳过并在状态里
写明 `无法分桶：...`。编一个 `default` 桶会把所有人的上下文混在一起，比不注入更糟。

### 降级是**可见**的，不是偷偷的

1. `group_context` 在注入块里加一行：
   `<note>本段语境的收集范围是当前会话（平台未提供群 id），不代表群内全部发言。</note>`
   —— 不写清楚，模型会以为它看到了整个群。
2. `cross_group_memory` 在块头写 `（会话级互通记录（平台未提供群 id，跨群粒度降级为会话级））`；
   如果所有记录都来自当前桶，就老实写 `（同一会话内的近期记录（尚无跨会话记录可互通））`，
   不吹成「跨群」。
3. `worldbook` 的 `detail` 里追加 `（group_id 缺席，按会话维度挂载）`。
4. `pipeline_status` 工具的 `last.scope` 直接给出 `kind` / `degraded` / `reason`。

### `group_id` 到位后会变成什么

协议扩字段之后，同一条代码路径会**自动**变成真正的群维度：

- `resolve_scope` 走第一个分支（`kind=group`，`degraded=False`）；
- 两处降级说明自动消失（它们的条件是 `scope.degraded`）；
- 历史按 `group:<gid>` 分桶，跨群记忆的 `[群:xxx]` 标签变成真群号；
- `worldbook` 里 `scope: ["789"]` 这类按群写的条目开始真正命中。

**不需要改阶段代码**，改写的是「谁给 `ident.group_id` 赋值」。

### 另一处能力缺口：拿不到「别人的群消息」

原 `group_context` / `cross_group_memory` 挂在
`event_message_type(GROUP_MESSAGE)` 上，靠「AstrBot 把每条群消息回调给插件」收集。
Jarvis 的 Python 宿主**没有**这个消息级事件通道，钩子只有 4 个时机。

所以历史是**自己攒的**（`history.py`）：`on_turn_begin` 记用户原话，
`on_turn_end` 把「原话 + 最终回复」写成一行 JSONL。代价如实写在这里：

> 只能看到**经过本宿主**的轮次。别人的群消息一条都收不到。

要让 `group_context` 名副其实，需要的是「平台事件通道」而不只是 `group_id`：
一个「消息旁路」能力位（每条群消息回调宿主）。那段代码的改动面在
`group_context.apply` 的取数处（`store.recent(...)` 换成从消息缓冲取），阶段框架
与其余五个阶段不受影响。

---

## 七、六个阶段各自做了什么

### `group_context`（complete）

原生：环形缓冲收群消息 → 请求时取「当前消息之前」的 N 条 → **消费式**注入
（注入过的从缓冲删除）。

这里：缓冲换成本管线的 `HistoryStore`。消费式用水位线实现（记上次注入到的 `rid`），
语义等价：注入过的不再重复，即使进程不重启也不会。当前这句原话按文本排除
（原生按「当前记录之前」截断，效果相同）。

保留原生的两条判据：

- 提示词里已有内置 `group_icl` 块（`You are in a group chat`）时跳过，避免重复注入；
- 只收 `user` 角色（`gc_include_assistant=true` 才把回复也算进去）。

### `cross_group_memory`（complete）

原生三路合并去重取最新：

- `by_uid`：该用户在所有群的发言；
- `pair_recs`：时间窗内与他共现的人；
- `by_gid`：当前群。

这里 `by_uid` / `by_gid` 由 `HistoryStore` 的索引直接提供。`pair_recs` 用的是原实现
同义的判据：遍历**这个用户自己的记录**，对每条去看它所在的桶，窗口内的其他人算互动
用户 —— 所以互动关系可以来自任何桶，这正是「跨群」的意思。

### `worldbook`（complete）

`entry.py` / `session.py` / `template.py` / `wildcard.py` / `lorebook.py` 逐条搬：

- 五道 gate（`enabled` → `scope` → 关键词/cron → 概率 → cron 只消费一次）；
- 会话缓存按 priority 排序、同 priority 新覆盖旧；
- `{user_id}` / `{user_name}` / `{user}` / `{time}` 通配符，未识别的占位符原样保留；
- 模板默认值表一字不改（`resident` / `chance` / `schedule` / `group` / `user`）。

三处替代：

| 原依赖 | 这里 | 理由 |
| --- | --- | --- |
| `apscheduler`（cron 调度） | `cron_matches` / `cron_window_open` 纯函数 | 见下 |
| `yaml`（lorefile） | JSON（`load_lorebook` / `dump_lorebook`） | 零依赖 |
| `pillowmd`（图片渲染） | 不做 | 宿主无渲染与图片发送 |

**cron 为什么能去掉调度器**：原实现用 APScheduler 只为了做一件事 —— 到点把
`entry._cron_fired_at` 置成当前时间，而 `in_cron_window` 只判
`now <= fired_at + duration`。等价于问：「`now - duration` 到 `now` 之间，cron 有没有
命中过某一分钟」。这在纯函数里直接算得出来，不需要常驻任务、重启也不丢窗口。对无状态
宿主是纯收益。

**一处刻意偏离原实现**：原 `SessionCache.attach` 每次都 `deepcopy` 新条目再
`enter_session()`，于是每个命中请求都把激活时间重置成「现在」、注入次数清零 ——
`duration` 永远不到期、`times` 永远用不完，这两个配置项在**连续命中**的条目上形同虚设。
这里改成「同名条目仍在会话里时接续它的激活时间与已注入次数」，语义回到字段本意。
代码注释里写清了这一处为什么改。

### `llm_perception`（partial）

完整的：本地时间、周几、工作日/周末、时段（上午/中午/下午/晚上/深夜）、公历节日表、
二十四节气（±2 天判「今日 / 临近 / 已过」）、平台标识、群聊/会话/私聊。

**缺的**：农历与法定节假日（含调休）。原生靠 `lunarcalendar` 与 `chinese-calendar`
两个第三方库 —— 零依赖要求下不做。原生在这两个库缺席时也是降级成「周末/工作日」，
本实现的降级结果与它一致。要补：把农历换算与节假日表做成内置数据（不是库）。

改写位置：原生是 `req.prompt = f"[{perception}]\n{req.prompt}"`；Jarvis 没有
`req.prompt`，所以前置到最后一条 `user` 消息（`prepend_user_text`）。

### `active_reply_prompt`（complete）

原生判据两步：`get_message_type() == GROUP_MESSAGE` 且
`provider_ltm_settings.active_reply.enable`。第一个在 Jarvis 里没有等价物（请求不带
消息类型），第二个是「插件去读内核配置」（宿主不给）。

所以判据换成**请求自身的证据**：提示词尾部有 `please react to it` 就说明这是 LTM 生成
的主动回复请求 —— 这个锚点正是原生实现用来定位的那段文本，用它当判据比猜「是不是群聊」
更准。替换动作逐字对应：`text[:match.start()] + replace_text`。

`ap_force=true` 时即使没有锚点也追加（备用开关）。

### `prompt_compress`（partial）

完整的：按行/按字裁两个注入块（保留**最新**）、`system` 总长兜底（从尾部最近的干净
`\n\n` 边界截断，不切半块标记）、幂等（本模块写入的省略说明行在计数时被排除，否则
每次请求再短一点，形成慢性漂移）。

**缺的**：可选 LLM 摘要（原生 `summary_enabled`）。它要主动调一次 LLM，而宿主没有
「插件主动调 LLM」的能力位（钩子是同步的，也没有 provider 句柄）。配置项存在但恒不
生效，README 与模块 docstring 都写明了。

**缺席不影响「真的减少 token」**：截断本身就减。见下面的实测。

---

## 八、实测（`examples/integration_pipeline.py`）

真实子进程、真帧协议。24 项断言全过，节选：

```
[ok] 插件已加载：['context-pipeline']
[ok] 钩子清单里有 on_llm_request：['on_llm_request', 'on_turn_begin', 'on_turn_end']
[ok] 工具清单 6 个，含 pipeline_status
[ok] 第一轮注入了时间感知
[ok] 第一轮没有群语境（历史还空着）
[ok] 第二轮注入了群语境块
[ok] 群语境块带结束标记（块完整）
[ok] 第二轮能看到第一轮的历史
[ok] 第二轮注入了跨群记忆块
[ok] summarize 阶段没有重复注入时间感知
[ok] 主动回复提示词已替换 / 锚点原文已消失
[ok] worldbook_add_entry 成功：已添加条目: 天气设定（priority=51）
[ok] 世界书条目被注入
[ok] 没有 group_id 时走了降级分支并写明范围
[ok] 阶段表 7 条 / self_learning 标为占位
[ok] 压缩省下 1371 字 / ≈1094 token
[ok] 压缩幂等（连跑两次结果相同）
[ok] 退出码 0
```

实际注入出来的 `system`（第二轮）：

```
你是群里的助手。
<system_reminder>下面是本群最近的聊天记录（包含其他群友的发言），供你参考当前群聊语境：
--- BEGIN GROUP CONTEXT ---
今天群里好安静
--- END GROUP CONTEXT ---
</system_reminder>
[跨群记忆]
（同一会话内的近期记录（尚无跨会话记录可互通））
[本会话] 今天群里好安静
[跨群记忆结束]
```

同一个请求的 `user`（时间感知后置）：

```
[发送时间: 2026-12-12 07:53:03 | 周六(周末) | 上午 | 平台: QQ | 群聊]
有人在吗
```

---

## 九、工具

| 工具 | 干什么 |
| --- | --- |
| `pipeline_status` | 阶段表 + 最近一次执行（每阶段 ran/skipped/error/detail）+ 历史统计 + 模块冲突 |
| `pipeline_simulate` | 用一条假 payload 跑一遍，返回注入结果（**不改**传入的 messages） |
| `worldbook_status` | 条目数/名称/生效中/坏正则/定时条目/加载警告 |
| `worldbook_add_entry` | 新增条目并落盘 |
| `history_tail` | 看某个桶的最近记录（留空列全部桶） |
| `compress_preview` | 试跑压缩，返回省下的字符/token 估数 + 幂等自检 |

「某个注入为什么没生效」的标准排查路径：`pipeline_status` 看 `last.stages` 里那一行
的 `skipped` 或 `error` —— 跳过与出错是分开的两栏，前者是预期内（开关关 / 缺 group_id /
没内容），后者才要翻日志。

---

## 十、部署注意

1. **`plugins/_shared/` 必须随插件目录一起发**。本插件用
   `_shared/plugin_config.py` 读配置；只复制 `context-pipeline/` 会在 import 期
   `ModuleNotFoundError: plugin_config`。
2. 私有数据在 `plugins/context-pipeline/var/`：`history/*.jsonl`（每桶一个文件）、
   `worldbook.json`。删掉即清空，不影响加载。
3. 历史文件名带桶键的 `sha1` 前 8 位：`session:qq:1` 与 `session_qq_1` 会 sanitize 成
   同一个名字，加哈希才真的唯一。
4. 兄弟模块用短名（`stages` / `history` / `compress` / `runtime` / `worldbook` /
   `stage_impl`）。`unittest discover -s plugins` 把全部插件放进同一个 `sys.modules`，
   若别的插件也用这些短名会冲突 —— 冲突时本插件会记进
   `_SHORT_NAME_CONFLICTS` 并在 `pipeline_status.module_conflicts` 里报出来（当前仓库
   没有冲突）。**测试必须用 `main.SIBLING_MODULES` 里的模块对象**，不要自己
   `import stages`：那会拿到另一个模块对象，`StageResult` 的类身份对不上，
   `isinstance` 静默判假。

---

## 十一、测试

```bash
cd A:\DSH\nexus\adapters\plugin-host-py
python -m unittest discover -s plugins\context-pipeline -p "test_*.py" -v
```

130 条（`test_main.py` 58 + `test_stages.py` 72），零第三方依赖，不起 HTTP 服务、
不碰真实 `var/`。

| 文件 | 覆盖 |
| --- | --- |
| `test_stages.py` | 每个阶段的注入/跳过/降级分支；`HistoryStore`（落盘、重启、水位线、坏行）；世界书引擎（cron 五段、模板默认值、会话缓存、通配符） |
| `test_main.py` | 阶段表形状与顺序、开关口径（平铺/嵌套/优先级）、`resolve_scope` 四种分桶、调度器顺序、**失败隔离六条**、钩子协同、工具契约、注入→压缩端到端降 token |

---

## 十二、状态

| 阶段 | 状态 |
| --- | --- |
| `group_context` | **complete**（群维度依赖 `group_id`，当前按会话/用户降级并写明） |
| `cross_group_memory` | **complete**（同上） |
| `worldbook` | **complete** |
| `llm_perception` | **partial** —— 缺农历与法定节假日（原生靠两个第三方库） |
| `active_reply_prompt` | **complete** |
| `prompt_compress` | **partial** —— 缺可选 LLM 摘要（宿主无 LLM 出站通道） |
| `self_learning` | **占位** —— C 批，67,502 行 |

编排器本体（阶段表、开关、失败隔离、顺序约束、状态面板）是 complete 的。
