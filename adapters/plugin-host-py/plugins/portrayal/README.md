# portrayal

人物画像 / 克隆人格：统计群友发言，拼出画像或人格设定的 prompt。

**状态：`partial`** —— 取资料**已实现**，**仍缺**：素材、生成、装人格三样。

`qq.get_stranger_info` 已实现（翻译成 OneBot `get_stranger_info`），实测
`portrait_fetch_info` 拿到完整 profile。

**仍缺**（三项都不在任何目录里）：
- `qq.get_group_msg_history` —— 翻群历史取素材；
- `llm.generate` —— 插件主动调模型写正文；
- `host.set_session_persona` —— 把 prompt 装进某个会话的人格。

---

原状态说明（保留）：分词、词频、活跃时段、口头禅、缓存、存档、prompt 组装
全部实现并测试；**翻群历史、主动调模型、按会话装人格**三件事宿主没有。

## 原插件做什么

`astrbot_plugin_portrayal`（996 行，含 `config/db/entry/llm/message/model`）：

| 指令 | 作用 |
|---|---|
| `/查看画像 @群友` | 打已存的画像 |
| `/画像 @群友 3` | 翻 3 页群历史，统计该人发言，让 LLM 写画像并存档 |
| `/克隆人格 @群友` | 同上，但产出的是「能当 system prompt 用」的人格 |
| `/切换人格 @群友` | 把人格装进当前会话，同步 bot 昵称/头像，清空对话历史 |
| `/恢复人格` | 还原默认人格与 bot 资料 |

外加 `on_llm_request` 把当前说话人的画像注入 system prompt。

## AstrBot 的什么机制迫使它那样实现

1. **画像没有存储层**，自己往 `portrayal.json` 写 `UserProfile` dataclass。
2. **翻历史要自己去重与续扫**。`MessageManager` 维护群级游标 + 用户级缓存：
   同一群多人查画像共用扫描进度，每翻一页把**所有**人的发言都缓存，
   缓存有 TTL，过期整群清掉。
3. **人格写在宿主里**：`persona_manager.update_persona` +
   `conversation_manager.update_conversation_persona_id`，还要
   `sp.put_async` 存一份原始 bot 昵称/头像（切人格会把 bot 资料一起改掉，
   不存就还不回来）。
4. **反查资料靠平台**：`get_stranger_info`。

## Jarvis 里换成什么

| 原来的东西 | 现在 |
|---|---|
| `UserProfile` dataclass | 同形，但 `FIELDS` 表驱动 `to_text()`，`from_dict` 容错 |
| `MessageManager` 一大段 | `MessageCache`：`collect` / `get`（TTL）/ `plan_scan` / 游标 |
| `_count_group_cached_messages` | `group_count()` |
| `UserProfileDB` | `ProfileStore`（JSON 往返 + 落盘 + 坏数据容错） |
| prompt 拼在 `LLMService` 里 | `build_persona_prompt()` 纯函数，返回 `{system, user}` |
| 模型输出直接用 | `clean_model_output()` 清 ``` 围栏 / 引号 / 「好的，以下是」 |
| 直接给 LLM 原文 | `analyze_messages()` 先统计：条数/字数/时段/词频/口头禅/表情/标点 |

**新增的一层是「统计」**：原插件把几百条原话整个塞进 prompt，模型只能自己
归纳。这里先算好统计再拼进 prompt，模型拿到的是一份摘要 + 样本，比纯原文更稳。

分词没引第三方：汉字按 **2 字滑窗**（「今天天气」→ 今天/天天/天气），
英文按词，再剔停用词。比按字切有信息量，比引 jieba 轻。

## 需要的平台动作

| 动作 | 语义 | 现状 |
|---|---|---|
| `session.context` | 会话身份 | ✅ |
| `qq.get_stranger_info` | 查群友资料 | ✅ |
| `qq.get_group_msg_history` | 翻群历史 | ❌ 缺 → 消息由调用方传 `messages` |
| `host.set_session_persona` | 把 prompt 装进会话人格 | ❌ 缺 → `portrait_switch_persona` 只出计划 |
| `llm.generate` | 插件主动调模型 | ❌ 缺 → `portrait_analyze` 返回 prompt 不返回正文 |

第三、五条决定了本插件的形态：`portrait_analyze` 返回**统计 + 拼好的 prompt**，
由内核去调模型，生成完再调 `portrait_save` 存回去。这条链路是真的，
只是中间那一步不在插件里。

## 工具

| 工具 | 说明 |
|---|---|
| `portrait_analyze` | 统计 + 拼 prompt（画像 / 克隆两套） |
| `portrait_save` | 存正文，`kind=clone` 时同时存人格 |
| `portrait_view` | 看已存画像 |
| `portrait_fetch_info` | 查群友资料（保留已有画像） |
| `portrait_switch_persona` | 出「切人格」执行计划（含 persona_id / 头像 URL） |
| `portrait_inject` | 返回注入块（`on_llm_request` 用） |
| `portrait_cache_plan` | 回答「缓存够不够 / 还要翻几页」 |
| `portrait_capabilities` | 缺口 |

## 测试

```
python -m unittest discover -s plugins/portrayal -p "test_*.py"
```

104 条。时间戳固定（`1787104800` = 2026-08-30 10:00 +08:00），缓存时钟注入，
存档用临时目录。

覆盖：资料 8、分词 7、口头禅 3、标点 2、时段 3、消息解析 5、统计 9、
缓存 14、存档 8、prompt 10、辅助 4、工具 30、清单 3。

## 缺什么（一句话）

统计与 prompt 是完整的；**素材要别人给**（没有翻历史），**正文要别人生成**
（没有主动调模型），**人格要别人装进会话**（没有按会话设人格的动作）。
