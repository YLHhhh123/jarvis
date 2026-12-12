# at-all

`/艾特全体 [消息]` —— 管理员可用，30 秒群级冷却。

**状态：`partial`** —— 平台部分**已实现**，问题出在接线。

**原缺什么**：`qq.send_group_at_all` 与 `message.send_text` 都无处可调。
**现在**：两个动作都已实现。`qq.send_group_at_all` 被翻译成 OneBot 的
`send_group_msg` + `{"type":"at","data":{"qq":"all"}}`；实测 `at_all_members`
真的走到它并返回 `at_mention=true`。

**仍缺**：宿主 `session_id` 为空 → 真实部署选路失败（P0-1）。

平台差异仍是数据表（`PLATFORMS_WITH_AT_SEGMENT`）：不支持 at 段的平台走
`message.send_text` 纯文本降级并明确告知用户收不到提醒。

## 原插件做什么

`astrbot_plugin_at_all` v1.2.0（197 行）：一条「@全体成员 + 一句话」的群公告，
只有管理员能用，30 秒冷却。在 `qq_official` 平台上降级成纯文本点名。

## AstrBot 的什么机制迫使它那样实现

原插件的模块文档自己记了两个平台缺陷、两个框架坑：

1. **`qq_official` 的出站链路静默丢掉 At 段。**
   `_parse_to_qqofficial()` 对 `At` 段是「logger.debug 后丢弃」，全段为 None 时
   `send` 直接 return —— **发出去是空消息**。必须降级成
   `Plain("@全体成员\n" + text)`，并且**如实告诉用户没有 @ 提醒**。
2. **`qq_official` 的入站消息不写 `role`。**
   基类 `is_admin()` 就是 `return self.role == "admin"`，所以恒为 False，
   连群主都会被拦。于是删掉 `@permission_type(ADMIN)`，改成运行时按平台分流：
   aiocqhttp 认 `sender.role`，qq_official 用 `admin_openids` 白名单。
3. **`event.send(str)` 会炸** —— 签名是 `send(MessageChain)`。
4. **`llm_tool` 不能叠平台/消息类型过滤器**，否则每收一条消息就 @ 全员一次。

## Jarvis 里换成什么

- **平台差异做成数据表**：`PLATFORMS_WITH_AT_SEGMENT` /
  `PLATFORMS_WITH_TRUSTED_ROLE` / `SUPPORTED_PLATFORMS`，
  `describe_platform()` 一次给出三项属性。不再是一层层 if-else。
- **`check_admin()` 保留双路径**：有可信角色就认 `is_admin` / `role`；
  没有就只认白名单，并且**把用户自己的 openid 回显给用户** ——
  否则他不知道该往白名单里填什么。
- **`build_message()` 返回动作描述**而不是 MessageChain：能发 At 段就
  `qq.send_group_at_all`（`at_mention=True`），否则 `message.send_text`
  且在正文前置 `@全体成员`、`at_mention=False`、附「成员收不到提醒」。
- **裸 str 的坑在 Jarvis 不存在**（工具只返回结构化结果），但意图保留：
  返回值里 `at_mention` 是布尔，调用方不会误以为发了提醒。
- **冷却抽成 `Cooldown` 类**，时钟可注入，测试不用真等 30 秒。

## 需要的平台动作（宿主当前都没有）

| 动作 | 语义 | 缺了会怎样 |
|---|---|---|
| `session.context` | 平台名 / chat_id / sender_id / role / is_admin | 拿不到身份，无法判权限 |
| `qq.send_group_at_all` | 发带 `At(qq="all")` 段落的群消息（真 @，有红点提醒） | 无法发真 @，只能走纯文本 |
| `message.send_text` | 向会话发纯文本 | 纯文本降级也发不出去 |

两个动作可以**只有后者**：那样插件会走降级路径并在返回值里标明
`at_mention=false` —— 这是设计好的行为，不是错误。

## 工具

| 工具 | 需要平台 | 说明 |
|---|---|---|
| `at_all_members` | `session.context` + 一个出站动作 | 真发。缺能力抛 `PlatformCapabilityMissing` |
| `at_all_precheck` | 无（拿不到上下文时用参数兜底） | 只回答「能不能发、发哪个动作、同不同步 @」 |
| `at_all_platform_support` | 无 | 查某平台的 at_segment / trusted_role / supported |

## 测试

`python -m unittest discover -s plugins/at-all -p "test_*.py"` → 43 条。
覆盖：openid 解析 4 条、平台表 4 条、权限双路径 8 条、消息构造 3 条、
冷却 5 条、预检 8 条、发送 6 条（含两条「缺哪个动作抛哪个」）、清单一致性 2 条。