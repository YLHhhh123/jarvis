# update-notice

向指定群发布更新公告：结构化模板 + 群选择 + 二次确认 + 历史。

**状态：`partial`** —— 平台发布**已实现**，**仍缺**：取群名。

**原缺什么**：最后一步「发出去」需要 `message.send_text`，当时没人实现。
**现在**：该动作是框架层通用动作，已通。

**仍缺**：绑定群时取群名要 `qq.get_group_info`，它不在 `platform_api.CATALOG`
里。降级已就绪：群名可手填。**另**：`session.context` 受 P0-1 影响。

---

原状态说明（保留）：解析、渲染、选群、预览、历史、持久化全部可用；
**真正发布需要平台动作** `message.send_text`。

## 原插件做什么

`astrbot_plugin_update_notice`（635 行）九个指令，流程是「先预览、再确认」：

| 指令 | 作用 |
|---|---|
| `/发公告` | 列可发群 |
| `/发公告 <群> <标题> [#版本] \| 项1 \| 项2` | 起草 + 出预览，**不发送** |
| `/发公告项 <内容>` | 追加更新项 |
| `/发公告选 1,3,5` | 先勾选群 |
| `/发公告确认` / `/发公告取消` | 确认或放弃 |
| `/发公告历史 [条数]` | 发布记录 |
| `/发公告绑定` / `/发公告解绑` | 管可发范围 |

## AstrBot 的什么机制迫使它那样实现

1. **`\s+` 会被内核压成单个空格**（`core/star/filter/command.py` 里
   `re.sub(r"\s+", " ", ...)`），所以**换行进不来**，更新项只能用行内分隔符
   `|` / `｜` / `;` / `；`。这条约束直接决定了 `parse_notice` 的形状 ——
   它不是设计选择，是被逼的。
2. **群选择要在一行里表达**，「群号 / 序号 / 全选 / 当前」混用，多个用逗号
   分隔 → `match_group` 有个四级优先顺序。
3. **权限走 `builtin_commands_extension.tier_api` 的四级超管**，缺该插件时降级
   成 `is_admin()`。
4. **配置里的预置群不写进 `groups.json`** —— 这样从配置删掉预置群能真正移除，
   不会被历史文件「钉住」。很细的一条，但删不掉群会很难受。

## Jarvis 里换成什么

| 原来的东西 | 现在 |
|---|---|
| `_parse_notice` | `parse_notice()`，返回 dict 或错误文案 |
| `_render_notice` | `render_notice()`，编号/前缀两种模式 |
| `_match_group` | `match_group()`，四级优先顺序照抄 |
| `_resolve_targets` | `resolve_targets()`，一个不认识就整体失败 |
| `pending` / `selection` 两个 dict | `PendingStore`（TTL）+ `PendingNotice` 对象 |
| `history` 列表 | `NoticeHistory`（截断 + JSON 往返） |
| `_tier` 异步取分级 | `resolve_tier()` / `check_tier()` 纯函数 |
| `_deliver` 带 `asyncio.sleep` | 同形，`send_interval` 可配（测试里设 0） |
| `_cfg` 逐字段 | `_load_config()` 一次读完 |

**「一个 token 不认识就整体失败」这条保留了**。静默跳过会让用户以为发到了
全部，其实漏了几个 —— 公告这种场景，漏发比报错难查得多。

**新增的如实说明**：`notice_confirm` 里如果部分目标群已被移出可发范围，
返回的 `summary` 会带「（N 个群已从可发范围移除，未发送）」。
原实现是静默只发剩下的。

## 需要的平台动作

| 动作 | 语义 | 现状 |
|---|---|---|
| `message.send_text` | 逐群发文本 | ✅ 在 CATALOG 里，但默认客户端不支持 |
| `qq.get_group_info` | 绑定时取群名 | ❌ 缺 → 退化成用群号当名字，`missing` 里如实列出 |

缺 `message.send_text` 时 `notice_confirm` / `notice_draft`（无确认模式）
**抛 `PlatformCapabilityMissing`**，返回体里不会出现「已发送」。

## 工具

| 工具 | 说明 |
|---|---|
| `notice_groups` | 可发群列表 |
| `notice_bind_group` / `notice_unbind_group` | 管可发范围 |
| `notice_draft` | 起草 + 出预览（不发送） |
| `notice_append_item` | 追加更新项，返回新预览 |
| `notice_confirm` | 确认发送 |
| `notice_cancel` | 取消 |
| `notice_select_groups` | 先勾选 |
| `notice_history` | 发布记录 |
| `notice_parse` | 只解析一条参数串（不建草稿） |
| `notice_capabilities` | 缺口 |

## 测试

```
python -m unittest discover -s plugins/update-notice -p "test_*.py"
```

103 条。时间戳全部注入（`now=1787104800`），待发状态时钟可注入。

覆盖：群匹配 9、选择解析 11、公告解析 12、渲染 8、杂项渲染 6、权限 7、
待发 10、历史 4、工具 35、清单 3。

其中两条专门钉「不发假消息」：
- `test_draft_preview` —— 预览阶段 `message.send_text` 调用次数必须是 0；
- `test_confirm_raises_without_platform` —— 缺能力时必须抛异常。

## 缺什么（一句话）

从参数到预览到历史全是真的；**最后一步「发出去」缺 `message.send_text`**，
以及绑定时取群名缺 `qq.get_group_info`（可降级）。
