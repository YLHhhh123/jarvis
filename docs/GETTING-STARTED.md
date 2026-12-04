# 从零到能对话

假设你手上是一台干净机器。读完应该能：在 `jarvis chat` 里说上话，并且能在 Telegram 里
收到它的回复。全程约 20 分钟，一半在等编译。

只想先确认它能不能跑，跳到 [FAQ Q1](#q1只想确认它能跑最少要做几步)。

---

## 一、环境要求

| 组件 | 版本 | 必需性 | 说明 |
|---|---|---|---|
| Rust | 1.75+ | 必需 | `cargo --version` 要能跑 |
| C 工具链 | MSVC / gcc 或 clang | 必需 | 只用来编 `rusqlite` 的 bundled SQLite |
| Python | 3.11+ | 接平台时必需 | 只用内核（`chat`/`serve`）不需要 |
| 模型端点 | 任何 OpenAI 兼容服务 | 必需 | 要有 `/v1/chat/completions` 与 `/v1/embeddings` |

内存 1 GB 以上，磁盘 500 MB（主要是编译产物）。运行时本身很小：二进制 9 MB 级，数据只
有 SQLite 和向量索引。本地 Ollama、局域网 newapi、官方 API 都行，只要兼容 OpenAI 协议。
需要**两个模型**：对话和嵌入 —— 嵌入只在启用向量语义检索时才真被调用，但配置里两项都要
有（缺嵌入配置时 `doctor` 会 `[WARN]`，不影响对话）。

## 二、构建

**Linux / macOS / WSL2：**

```bash
cargo build --release -p jarvis
./target/release/jarvis --version      # 应看到 jarvis 0.1.0
```

要全静态产物（能在任意发行版跑，不查宿主 glibc）：

```bash
rustup target add x86_64-unknown-linux-musl
./scripts/build-linux.sh --musl        # → dist/jarvis-linux-musl-x86_64，约 9.4 MB
```

`--both` 同时出 gnu 和 musl 两份。WSL2 直接用这套命令。

**Windows** 需要 MSVC 环境。先找到 `vcvars64.bat`（VS 2019/2022 或 Build Tools 都行；
`Get-ChildItem -Recurse -Filter vcvars64.bat` 可定位），在**同一个** shell 里构建：

```powershell
$vcvars = "${env:ProgramFiles}\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat"
cmd /c "`"$vcvars`" >nul 2>&1 && cargo build --release --target x86_64-pc-windows-msvc -p jarvis"
.\target\x86_64-pc-windows-msvc\release\jarvis.exe --version
```

## 三、最小配置

内核在当前目录找 `jarvis.toml`；找不到就用内置默认值（`doctor` 会显示 `[WARN] 配置文件:
未找到`）。默认值指向 `http://127.0.0.1:3000/v1`，通常对不上你的端点，所以要写一份。

```toml
# jarvis.toml
[llm]
base_url = "http://127.0.0.1:3000/v1"
model    = "your-chat-model"
# api_key 留空 → 读环境变量 JARVIS_LLM_KEY（推荐）

[embedding]
base_url = "http://127.0.0.1:3000/v1"
model    = "your-embedding-model"
# api_key 留空 → 读 JARVIS_EMBED_KEY
```

凭据走环境变量，别写进文件（配置文件通常跟着仓库走，容易误提交）：

```bash
export JARVIS_LLM_KEY=sk-...  JARVIS_EMBED_KEY=sk-...
```

```powershell
$env:JARVIS_LLM_KEY = "sk-..."; $env:JARVIS_EMBED_KEY = "sk-..."
```

**`base_url` 带不带 `/v1` 都可以**，客户端会自己判断；但端口路径不是标准形态时（如
`/api/v1`）建议写完整。**相对路径的基准是配置文件所在目录**，不是 cwd ——
`db_path = "jarvis-data/memory.db"` 在 `--config /etc/jarvis/jarvis.toml` 时会落到
`/etc/jarvis/jarvis-data/memory.db`，生产环境建议用绝对路径或配 `--data-dir`。完整可选项
见 `jarvis.toml.example`（九个配置节，全部带注释）。

## 四、自检

```bash
jarvis doctor
```

这一步**不碰外部状态**：不发网络请求、不起子进程、不开服务。它只读配置、打开数据库、跑
一次协议编解码往返和向量运算。所以配置有问题时它一定能给出答案。

```
[OK] 配置文件: jarvis.toml
[OK] LLM: your-chat-model @ http://127.0.0.1:3000/v1
[OK] LLM api_key: 已配置
[OK] 协议编解码往返正常
[OK] 向量运算正常（相同向量相似度 1.0000）
[OK] 执行器可构造

=== 配置生效性 ===
  [OK] [exec] max_concurrent: 4（按 exec 构造路径复核 4）[默认]

=== 大脑插件 ===
  插件 8 个：成功 3 / 失败 0 / 跳过 5
```

**怎么读：** `[OK]` 正常；`[WARN]` 是「能用但你可能想知道」；`[FAIL]` 必须修。「配置生
效性」那节报的是**生效值**不是配置值 —— 这是本项目历史上出现最多的缺陷类型，所以单独成
节。「大脑插件」里 `跳过 5` 是正常形态：没配语音、没配团队，那五个本来就该跳过
（`skipped` 不是失败）。

然后验证两侧真能配合 —— 它会 spawn 一个 `jarvis exec` 子进程，下发 `echo` 任务并收完
阶段回报：

```bash
jarvis wired       # → 接线自检通过：5 个阶段，输出 "jarvis-wired-ok"
```

共 5 次阶段汇报覆盖 4 个阶段（`Accept → Run → Verify → Done`）—— `Run` 发两次：
「正在启动子进程」和跑完，因为启动与完成是两个可观测事件。

## 五、导入人格

人格可选但强烈建议 —— 没有核心人格时它用空人格说话，风格很不稳定。

```bash
jarvis persona import main deploy/personas/assistant.txt
# → 已导入核心人格: main（1165 字）／来源: file:...／完整性: 通过
```

三份模板：`assistant.txt`（通用助手，先结论后解释）、`companion.txt`（陪伴型）、
`engineer.txt`（工程向）。启用它在 `jarvis.toml` 里加 `[persona]` 的
`default_persona_id = "main"`。

**核心人格是 write-once 的。** 导入后不能改 —— 想换内容要先 `delete` 再导入，`delete`
需要确认串与 id 完全一致。这不是不方便，是设计：人格是「我是谁」的锚点，能被一条命令改
掉的话「人格不可篡改」就只是提示词里的一句愿望。**不要试图用 SQL 改它** —— 库里有触发
器，`UPDATE` 和 `DELETE` 都会 `RAISE(ABORT)`。

```bash
jarvis persona show main        # 内容 + 完整性校验 + 演化层
jarvis persona delete main --confirm main
```

## 六、首次对话

```bash
jarvis chat
```

会先打印启动信息（模型、嵌入、人格、召回策略、执行部并发、团队状态），然后给提示符：

```
> 你好
> 我叫小明，我的服务器是 10.0.0.5
> 我刚才说我服务器地址是多少？      ← 能答对说明会话历史在工作
> 跑一下 uname -a                  ← 返回里 executed: true 表示走了执行部
```

退出是 Ctrl-D（Linux）或 Ctrl-Z 回车（Windows）。**`chat` 和 `serve` 走完全相同的装配路
径**（`assemble::assemble`），所以这里能跑通的配置，HTTP 模式一定能跑通，反之亦然。

## 七、接 Telegram

Telegram 最省事：不需公网 IP，不需额外服务，一个 token 就够。

**① 拿 token。** 在 Telegram 找 `@BotFather` → `/newbot` → 起名 → 拿到形如
`123456789:AAH...` 的 token。

**② 起内核服务。**

```bash
jarvis serve --bind 127.0.0.1:8787
curl -s http://127.0.0.1:8787/v1/health     # 看到 {"ok":true,...} 就行
```

**③ 装并配适配器。**

```bash
cd adapters/core
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp config.toml.example config.toml
```

```toml
[core.jarvis]
base_url = "http://127.0.0.1:8787"   # 指向 ② 起的服务

[adapters.telegram]
enabled   = true
bot_token = "123456789:AAH..."       # BotFather 给的
mode      = "polling"                # 长轮询，不需要公网
```

**④ 校验再启动**（Windows 的 venv 路径是 `.venv\Scripts\pip.exe`）：

```bash
.venv/bin/python -m jarvis_adapter.main --config config.toml --check-config
.venv/bin/python -m jarvis_adapter.main --config config.toml
```

**别跳过 `--check-config`。** 它按每个插件的 `config_schema` 校验必填项，错误带插件名和
键名（`telegram: 缺少必填配置项: bot_token`）。直接启动只会看到一条含义模糊的失败。

**⑤ 测试。** 在 Telegram 里找 bot 发「你好」，第一次可能等一两秒（长轮询在拿 update）。
群里不回是设计 —— 默认 `group_respond_all = false`，群里必须 @ 它。

## 八、接别的平台

同样四步（起 serve → 配 `[adapters.<name>]` → `--check-config` → 启动），只换配置节：

```toml
# QQ：OneBot v11 反向 WebSocket（NapCat 主动连过来）
[adapters.qq]
enabled = true
bind = "0.0.0.0"
port = 6221
access_token = "和 NapCat 那边填同一个"
bot_self_id = "你的机器人QQ号"

# Discord（必须在 Developer Portal 开 MESSAGE_CONTENT 特权 intent）
[adapters.discord]
enabled = true
bot_token = "..."

# 企业微信
[adapters.wecom]
enabled = true
corp_id = "..."
corp_secret = "..."
agent_id = 1000002
callback_token = "..."
encoding_aes_key = "..."
```

QQ 有额外前提：NapCat / SnowLuma 那边要配**反向 WS 客户端**，地址指向
`ws://<适配器地址>:6221/ws`。适配器是服务端，NapCat 是客户端 —— 这是 OneBot v11 的「反
向 WS」模式，和 AstrBot 完全一样，NapCat 侧一行配置都不用改。每个平台的 `plugin.toml` 里
有完整 `[config_schema]`。

所有验证一条命令一条：

```bash
jarvis --version && jarvis doctor && jarvis wired
jarvis persona list && jarvis index status
curl -s http://127.0.0.1:8787/v1/health
cd adapters/core && .venv/bin/python -m jarvis_adapter.main --check-config
```

## 九、10 条 FAQ

### Q1：只想确认它能跑，最少要做几步？

三步，不配任何模型也行：

```bash
cargo build --release -p jarvis
./target/release/jarvis doctor     # 会 WARN 缺 api_key，但其他全绿
./target/release/jarvis wired      # 不需要 LLM，验证两侧接线
```

`doctor` 和 `wired` 都不需要模型端点，只有 `chat` / `serve` 需要。

### Q2：`doctor` 报 `[WARN] LLM api_key 未配置`，但我在 `jarvis.toml` 里写了。

两件事按顺序查：**环境变量优先级高于文件** —— shell 里有个空的 `JARVIS_LLM_KEY`（之前
`export` 过空串）就会覆盖文件里的值，用 `env | grep JARVIS` 确认。**配置文件没被读到**
—— `doctor` 开头会打 `配置文件: <路径>` 或 `未找到 jarvis.toml`；找不到时它用的是内置
默认值（`127.0.0.1:3000`），你写的那份根本没生效，用 `--config` 显式指定试试。

### Q3：`doctor` 说「语义检索未启用」，怎么开？

需要四个条件全满足，缺一个都会退回关键词召回：`[embedding]` 三项都配了 /
`[memory] index_path` 指向的文件存在 / 该文件里有向量（非空）/ 嵌入端点可达且模型名正确
（`MemoryIndex::open` 会真调一次 `probe_dim()`）。

索引文件不会自己出现，要主动建：

```bash
jarvis index status      # 看现在什么状态（不联网）
jarvis index rebuild     # 把记忆库里所有内容重新嵌入
```

`rebuild` 会调嵌入服务，N 条记忆 = `ceil(N/batch_size)` 次请求；中途失败不中断（坏数据
跳过并记日志，其余照常建）。之后 `doctor` 应显示 `召回后端: vector（语义检索）`。

### Q4：它说「服务暂时不可用，请稍后重试」—— 是 LLM 挂了？

这句话是降级文案，覆盖多种故障（LLM 超时、返回垃圾 JSON、上游 5xx）。要看真正原因看日
志：`RUST_LOG=debug jarvis chat`，或 `journalctl -u jarvis -f`。

降级策略**可配置**（`[brain.fallback]`，缺省 `rule_based`）：

```toml
[brain.fallback]
on_decide    = "rule_based"   # fail | rule_based | degrade
on_summarize = "rule_based"
```

- `fail`：整轮失败，如实报错。最保守，适合对外服务。
- `rule_based`（缺省）：按命令特征猜 —— 以 `/`、`$`、`#` 开头，或含「执行」「运行」
  「跑一下」就直接执行，否则回固定文案。这是旧版本写死在装配代码里的行为。
- `degrade`：回一句「服务暂时不可用」，不执行任何东西。

两个调用点分开配，因为代价不对称：**判断失败**时执行部还没动（猜错就是执行错东西，
对外服务建议 `fail` / `degrade`）；**汇总失败**时任务已跑完（抛错等于「活干了但用户
不知道结果」，还会诱导重试导致重复执行，所以通常留 `rule_based`，把执行轨迹原文给
用户）。

不写这一节时行为与旧版本逐字相同。改了之后跑 `jarvis doctor`，在「配置生效性」一节
能看到两行生效值并标 `[默认]` / `[自定义]` —— 这是确认「真的生效了」的唯一地方。

### Q5：群里 @ 它不回，私聊正常。

默认 `group_respond_all = false`，群里必须 @ 才回。想让它对每条消息都回，把这一项设
`true` —— **但那等于让 bot 在每个群里当复读机**，还容易撞平台风控。更常见的做法是按群配
置，注意配置键是 `group_rules`（不是 `groups`）：

```toml
[core.behavior.group_rules."123456789"]
enabled = true
require_mention = false    # 这个群里不 @ 也回
```

`group_rules` 的未知键会**直接报错**而不是忽略 —— 拼错的 `require_mentions` 会让「这个
群怎么还在乱回」变成查半天的悬案，所以宁可启动时炸。另外检查 `deny_from`：显式拉黑的优
先级高于一切「允许」类判断。

### Q6：`jarvis serve` 起了，但适配器连不上。

按顺序查：**地址**（`serve` 默认绑 `127.0.0.1:8787`，只能本机访问；适配器在容器或另一
台机器上时要 `--bind 0.0.0.0:8787`）；**curl 通不通**（
`curl -s http://127.0.0.1:8787/v1/health`）；**适配器侧的 `base_url`**（在
`[core.jarvis]` 下，注意键名小写 `jarvis`）；**代理变量**（有 `HTTP_PROXY` / `ALL_PROXY`
时 `127.0.0.1` 的请求可能被塞进代理，设 `NO_PROXY=localhost,127.0.0.1,::1` —— 这个坑在
测试和基准脚本里都踩过，表现是「随机超时」）。`serve` 自己不做认证，鉴权应在外层反代做。

### Q7：QQ 适配器启动报「端口 6221 已被占用」。

最常见是上一次没退干净的进程还占着：`ss -ltnp | grep 6221`（Linux）或
`netstat -ano | findstr 6221`（Windows），找到 PID kill 掉。另一种可能是 NapCat 自己占
了这个端口（配置写反了）—— 记住**适配器是服务端**，NapCat 是客户端，NapCat 那边配的是
「反向 WS 地址」，不该监听 6221。这个检查是启动前的 bind 预检，故意放在启动阶段而不是等
第一次发消息才发现 —— 那时错误会离现场很远。

### Q8：改了 `jarvis.toml` 要重启吗？

要。没有热重载，适配器的配置对象甚至是 `frozen` 的。原因：热重载要回答一串没有好答案的
问题 —— 旧连接的待发消息怎么办、重载期间的消息丢了谁负责、某个插件重载失败时是回滚整份
配置还是只跳过它。「新配置生效了一半」这种状态几乎无法观测。代价是重启（内核 6 ms + 装
配，适配器约 2 秒），收益是「配置永远是确定的」。`doctor` 会把配置值和生效值并列打出
来，所以重启后「我改了但没生效」一眼能看出来。

### Q9：人格演化会不会把它变成别的东西？

不会，三重物理约束：核心人格在**类型层面**不可变（`Arc<str>` 私有字段，只暴露不可变访问
器）；库里**有触发器**（任何 `UPDATE`/`DELETE` 都 `RAISE(ABORT)`，想绕过要
`DROP TRIGGER`，那是显式攻击不是 bug）；读取时**校验 sha256**。演化出的「特质」是**低权
重补充**：单条 ≤0.20、总量 ≤0.80、永远低于核心的 1.00，条数上限 12，且每条必须有证据。
演化默认**关闭**，配 `[persona] evolve = true` 打开（另有 `evolve_min_turns` /
`evolve_cooldown_turns` / `evolve_min_confidence` 三个节奏参数）。
`jarvis persona show main` 能看到核心内容、完整性校验结果和当前特质。

### Q10：`cargo test` 有一条测试失败，是环境问题吗？

先看是哪一条。当前已知一条：`jarvis-brain` 的
`audio::tests::multipart_body_is_well_formed` —— 测试输入已改成 `jarvis 项目`，但断言
里的字面量还是改名前的 `Nexus 项目`，属于改名收尾时漏改的一处断言，与你的环境无关。除
这一条，`cargo test --workspace`（1,075 个用例）其余全绿。

遇到**别的**失败按这个顺序排查：**代理变量**（带 `HTTP_PROXY` 的环境里测试会随机失败，
且每次失败的用例都不一样，表现像并发时序问题实际是代理超时 ——
`unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy` 后设
`NO_PROXY="localhost,127.0.0.1,::1"`）；**端口占用**（适配器测试会真 bind 6221 等端
口）；**`c-native`**（`cargo test -p jarvis-cvec --features c-native` 需要 cc 工具
链，默认 feature 不会碰它）。

适配器侧有 1,230 个测试函数，在本机实测波动明显：同一份代码连续几次运行，通过数在
1,010–1,077 之间变化。已知两类原因 —— 环境变量隔离不彻底（`jarvis_adapter__*` 前缀的
变量在用例间泄漏）、以及端口冲突。CI 里跑建议加 `-p no:randomly` 并串行执行。
