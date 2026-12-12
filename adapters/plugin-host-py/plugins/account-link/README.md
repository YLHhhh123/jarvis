# account-link

用验证码把 Telegram 号与 QQ 号认成同一人，**并把管理员权限同步过去**。

**状态：`partial`** —— 平台部分**已实现**，但**真实部署里拿不到 `session_id`**。

`session.context` 这个动作框架已实现（把 `qq:group:123` 解成
`platform/scope/chat_id`），但宿主注入的 `session_id` 是空串、执行部又会把它从
params 里剥掉，所以适配器拿到的仍是空。详见 `docs/PLUGIN-STATUS.md` 的 P0-1。

这是本批唯一「核心业务完全实现」的插件：
验证码、绑定表、权限同步、JSON 落盘全部 `complete` 且测试覆盖；
只有「我是谁」这一步需要平台动作 `session.context`。

## 原插件做什么

`astrbot_plugin_account_link`（204 行）：

```
1. QQ 私聊发 /绑定码          → 6 位码（10 分钟有效）
2. TG 私聊发 /绑定 123456     → 绑定成功，TG 号立刻获得同样的管理员权限
3. /我的绑定                  → 看绑了谁
4. /解绑                      → 解除绑定，把同步过去的权限收回来
```

为什么它和 `account_bind` 不重复：`account_bind` 做的是**同类账号会话合并
+ 好感度按主号累计**；本插件做的是**跨平台身份打通 + 权限同步**，方向相反。
（这正是 `DECISIONS.md` 里记的「反例 2」。）

## AstrBot 的什么机制迫使它那样实现

| 机制 | 后果 |
|---|---|
| 身份键只能是 `platform:sender_id`（`event` 是唯一知道"我是谁"的东西） | 到处 `_umo(event)`，两个平台之间没有公共用户表 |
| 管理员分两套：`cmd_config.json` 的 `admins_id` 与 `sp` 键 `tier_ids`（顶级/中级/普通三级） | 两套都要写，且 `sp` 是键值不是文档 → 必须「读全量 → 改 → 写回」 |
| 验证码要跨重启 | 落 `sp` 的 `account_link.codes`，签发时顺手清过期 |

## Jarvis 里换成什么（这层全是 complete）

| 原实现 | 这里 | 差别 |
|---|---|---|
| `random.randint(0, 999999)` | `secrets.randbelow` 逐位生成 | `random` 是可预测 PRNG，6 位码只有 100 万种，安全性本来就薄，至少别用错库 |
| `sp.global_put` 存 codes | `CodeStore`：TTL + 单次使用 + 重签发作废旧码 + 失败计数（5 次封） | 多了爆破防护；原实现没有 |
| `pairs[key] = other; pairs[other] = key` | `PairStore.link()` 双向对称，重新绑定会先拆旧关系 | 原实现不拆旧关系，会留三角 |
| `_grant_like` 读 cfg + 读 sp 分两处 | `AdminDirectory`：一个可序列化结构装 `admins_id` + 三级 `tier_ids` + `grants` | 权限表终于能整体备份/测试 |
| `_revoke_like` **盲删 dst_id** | `revoke()` 只回收 `grants` 里记着的那部分 | **修掉原实现的真缺陷**：以前一个本来就在 `admins_id` 里的人解绑会被顺手降权 |

`AdminDirectory.grant()` 的语义：**只同步 src 真有的等级**。
src 在 `admins_id` 才同步 admins；src 在哪几级 tier 就同步哪几级 ——
绝不凭空给顶级权限。跨平台同号（TG 100 与 QQ 100）在权限表里是同一个裸 id，
无从区分，此时只记录不给（有回归测试钉住）。

## 需要的平台动作（只有一个）

| 动作 | 语义 | 缺了会怎样 |
|---|---|---|
| `session.context` | 当前平台名 + 发送者 id | 无法自动判断身份；但**显式传 `platform` + `user_id` 时完全不碰它** |

这意味着：验证码 / 绑定 / 权限同步三块**现在就能用**，只要调用方给出身份键。
内核或别的插件可以直接调这些工具。

## 工具

| 工具 | 需要平台 | 说明 |
|---|---|---|
| `account_link_issue_code` | `session.context`（或传参） | 发 6 位码 |
| `account_link_redeem` | 同上 | 兑换 + 自动同步权限 |
| `account_link_my_binding` | 同上 | 查绑定 |
| `account_link_unbind` | 同上 | 解绑 + 回收自己的授权 |
| `account_link_permissions` | 无 | 查权限画像（是否 admin / 占哪些级 / 本插件授过什么） |
| `account_link_capabilities` | 无 | 列出 complete 的三块与缺的动作 |

## 落盘

`$JARVIS_PLUGIN_DATA/account_link.json`（缺省 `<插件目录>/data/account_link.json`），
结构 `{codes, pairs, admins:{admins_id, tier_ids, grants}}`。
写入走「临时文件 + `os.replace`」—— 原实现直接覆盖，进程被杀会留半个 JSON，
下次读就是默认值，绑定关系凭空消失。

## 测试

`python -m unittest discover -s plugins/account-link -p "test_*.py"` → 70 条。
覆盖：身份键 4、验证码生成 5、CodeStore 10、PairStore 8、AdminDirectory 14
（含「只同步 src 真有的等级」「revoke 不误删」「只回收自己授的级别」三条回归）、
服务层 16（发码→兑换→同步→解绑→回收 全链路 + 跨实例持久化 + 坏文件不炸）、
工具层 11、清单 1。