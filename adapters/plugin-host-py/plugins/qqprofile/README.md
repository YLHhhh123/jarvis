# qqprofile

QQ 资料管理：头像 / 昵称 / 签名 / 在线状态 / 换人格时联动的资料切换。

**状态：`partial`** —— 43 条状态表、人格解析、头像缓存命名、同步决策全部实现并测试；
五个资料写入动作依赖平台。

## 原插件做什么

`astrbot_plugin_qqprofile`（247 行，从 `astrbot_plugin_utils` 拆出）：

- `/设置头像`（引用一张图）/ `/设置昵称` / `/设置签名` / `/设置状态`
- `/切换资料人格 <人格ID>` —— 切人格的同时把昵称与头像换成该人格那一套
  （头像按 `<persona_id>.jpg` 缓存在插件目录）
- `/人格列表`

状态名是 QQ 那套中文名（「摸鱼中」「emo中」「timi中」…），共 43 条，
每条对应一对 QQ 侧枚举号。

## AstrBot 的什么机制迫使它那样实现

1. **资料操作全在 `event.bot` 上**：`set_qq_avatar` / `set_qq_profile` /
   `set_self_longnick` / `set_online_status` 都是 aiocqhttp 适配器给 OneBot
   客户端加的扩展方法。换平台就全没有 → 每条命令都挂着
   `@platform_adapter_type(AIOCQHTTP)`。
2. **头像要先下载再当文件发**：引用消息里给的是 URL，`set_qq_avatar(file=...)`
   吃本地路径更稳。原实现把 `https://` 硬改成 `http://` —— 那是当年 NapCat 的
   怪癖，**不是业务需要**（这里没有照搬）。
3. **头像缓存按人格名命名**：`StarTools.get_data_dir(...) / "avatar" / f"{persona_id}.jpg"`。
   这样切回上一个人格不用重新上图。
4. **"当前人格"要查会话**：`conversation_manager` → `conversation.persona_id`
   → 退到全局默认人格。Jarvis 没有对应物。
5. **自己维护 `curr_nickname` 缓存**判断要不要再打一次 API —— 因为 AstrBot
   没有「资料变更事件」。这个缓存有个真 bug：首次同步时 `curr_nickname` 恰好
   等于目标人格名 → 判定「不用改」→ **首次不同步**。

## Jarvis 里换成什么

- **43 条状态表逐条照抄**，加 `resolve_status()` 做归一（去空白 / 引号 /
  大小写不敏感 / 少量别名如「摸鱼」→「摸鱼中」）。枚举号一个都没猜。
- **人格来源换 `host.list_personas`**：不再碰 `provider_manager.personas`
  与 `conversation_manager`。
- **同步决策抽成 `decide_sync()`**，以「上次同步到的人格 id」为唯一依据 ——
  修掉原实现首次同步判不出的 bug。返回 `{nickname, avatar, avatar_path, reason}`。
- **头像缓存路径 `avatar_cache_path()` 会消毒人格名**：人格名是管理员可编辑的，
  原实现直接拼 `f"{persona_id}.jpg"`，出现 `../` 就写到目录外。
- **五个资料写入走 `platform_api`**。

## 需要的平台动作（宿主当前都没有）

| 动作 | 语义 |
|---|---|
| `session.context` | 当前/引用消息里的图片 URL、会话身份 |
| `host.list_personas` | 人格列表（name / prompt） |
| `media.download` | 把 http(s) 图片下到本地路径（缓存头像） |
| `qq.set_qq_avatar` | 设机器人 QQ 头像（URL 或本地路径） |
| `qq.set_qq_profile` | 设机器人 QQ 昵称 |
| `qq.set_self_longnick` | 设机器人的 QQ 个性签名 |
| `qq.set_online_status` | 设在线状态（`status` + `ext_status` 两个 QQ 枚举号） |

## 工具

| 工具 | 需要平台 | 说明 |
|---|---|---|
| `qqprofile_status_table` | 无 | 43 个状态名 |
| `qqprofile_resolve_status` | 无 | 状态名 → 枚举号，不设置 |
| `qqprofile_sync_plan` | 无 | 预览「切到该人格会不会改昵称/头像」 |
| `qqprofile_capabilities` | 无 | 必需动作与缺哪些 |
| `qqprofile_list_personas` | `host.list_personas` | 人格列表 |
| `qqprofile_set_nickname` | `qq.set_qq_profile` | |
| `qqprofile_set_longnick` | `qq.set_self_longnick` | |
| `qqprofile_set_status` | `qq.set_online_status` | 状态名不认识时**本地就拒绝**，不先问平台 |
| `qqprofile_set_avatar` | `qq.set_qq_avatar`（+ `session.context` / `media.download`） | 带 `persona_id` 时顺手缓存 |
| `qqprofile_switch_persona` | `host.list_personas` + 两个写入 | 切人格并同步资料 |

## 测试

`python -m unittest discover -s plugins/qqprofile -p "test_*.py"` → 51 条。
覆盖：状态表 3（含 43 条计数与 12 条枚举号抽查）、状态解析 8、人格 4、
头像路径 4（含目录穿越）、同步决策 6、图片提取 4、工具层 21、清单 1。