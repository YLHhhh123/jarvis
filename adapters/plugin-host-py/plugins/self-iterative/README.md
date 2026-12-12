# self-iterative

让 AI 读插件代码、生成改动，**由人审核后才落盘**。

**状态：`partial`** —— 读文件、列目录、diff 生成、提案存档、基线校验、备份、
原子写、白名单全部实现并测试。标 partial 是因为三件**平台相关**的事没做
（宿主没这些能力）：

| 原能力 | 现状 |
|---|---|
| `dev_check_logs` 读**内存**日志 | 改成读日志文件尾部（`host.stream_logs` 缺） |
| `dev_load_plugin` 热加载 | ❌ `host.reload_plugin` 缺 |
| `dev_uninstall_plugin` 卸载 | ❌ `host.uninstall_plugin` 缺 |

## 原插件做什么

`astrbot_plugin_self_iterative_core`（534 行 + `utils/tools.py` 426 行）七个
LLM 工具：读文件、**整文件覆盖写**、列目录、读内存日志、列插件、加载插件、
卸载插件。外加一层 `whitelist_users`（全局 `admins_id` 会并进来）。

## AstrBot 的什么机制迫使它那样实现

1. **`dev_write_file` 是整文件覆盖。** 工具描述里那几百字（"STOP! Do NOT
   guess the code"、"MANDATORY VERIFICATION"、"LOG INTERPRETATION RULES"）
   全是在防「模型没读全就覆盖，一次抹掉几个月改动」。
2. **没有事务、没有 diff、没有回滚。** 写完只能靠日志判断：
   `File changed` + `Loading plugin...` = 成功；
   只有 `File changed` = 插件没装，得调 `dev_load_plugin`。
3. **白名单是硬门槛**，且**为空时拒绝**（不是放行）。

## 为什么这里要偏离原实现

任务明确要求：**做成「生成 diff 供人工审」而不是自动改**。理由不止一条：

- **AstrBot 改坏了能重启；Jarvis 的插件进程被内核管着**，改坏一个文件可能让
  整个宿主起不来。
- **整文件覆盖 + 无 diff + 无回滚 = 一次手滑丢全部逻辑。**
- **「让 AI 直接改自己」不可审计**：改了什么、为什么改、谁批准的，三样都没有。

所以本插件**保留意图、改掉落点**：读/列/看日志照做，写改成「提案 → 审 → 显式落盘」。

## 落盘的四道闸

```
iter_propose_change  →  生成统一 diff，存 pending/<change_id>.json，**不碰文件**
                          ↓（人工审阅 diff）
iter_apply_change(dry_run=true)  →  只校验，不写
                          ↓（用户明确同意）
iter_apply_change(dry_run=false) →  四道闸逐个过
```

四道闸：

1. **路径**：`safe_join()` 挡住 `../` 逃逸，只允许文本扩展名。
2. **目标已存在**：不凭空创建文件（模型给错路径时宁可报错）。
3. **基线指纹**：`base_hash = sha256(提案时的原文件)`。落盘前重读一次比对 ——
   文件在这期间被别人改过就拒绝，**绝不覆盖别人的改动**。
4. **备份**：写前存 `<file>.bak.<时间戳>`；备份失败就放弃写入。
   写入本身是原子替换（`tmp` + `os.replace`）。

**`dry_run` 默认 `True`**。这是刻意的：模型最容易做的事就是「顺手调一下 apply」。

## 工具

| 工具 | 说明 |
|---|---|
| `iter_read_file` | 读文本文件（行号、大小、超限拒绝） |
| `iter_list_files` | 列目录（跳 `__pycache__` / 隐藏目录） |
| `iter_list_plugins` | 列所有插件（文件数、是否有 `main.py`） |
| `iter_check_logs` | 读日志尾部 |
| `iter_propose_change` | 生成 diff 提案（不写盘） |
| `iter_list_changes` | 列待审提案 |
| `iter_discard_change` | 丢弃提案 |
| `iter_apply_change` | 落盘（默认 dry_run） |
| `iter_capabilities` | 能力边界 |

## 权限

`iter_*` 全部工具第一行都过 `check_permission()`：

- `enable_whitelist=false` → 全放行（只该在本机调试用）；
- 白名单**为空** → 拒绝（空配置不能等于"谁都能改代码"）；
- 拿不到 `user_id` → 拒绝。

宿主没有「工具调用的身份上下文」，所以约定调用者把 id 放进 `args["user_id"]`。
这是本插件与宿主之间的一个临时约定，写在这里以免以后忘。

## 测试

```
python -m unittest discover -s plugins/self-iterative -p "test_*.py"
```

85 条。全部用临时目录，**不碰真实插件文件**。

覆盖：白名单 5、权限 5、路径安全 5、文本判定 3、diff 7、读文件 5、列目录 4、
日志尾 4、落盘 13、提案存档 9、工具 25、清单 1。

三条关键断言：

- `test_apply_defaults_to_dry_run` —— 不传 `dry_run` 时文件**必须**不变；
- `test_apply_conflict_rejected` —— 提案后文件被改过，落盘**必须**被拒；
- `test_propose_change` —— 提案阶段文件**必须**不动。

## 缺什么（一句话）

读、列、diff、审、落盘（带备份与冲突检测）都是真的；**没有热加载/卸载**
（改完要外部重启宿主），**日志只能读文件**（宿主不暴露内存日志）。
