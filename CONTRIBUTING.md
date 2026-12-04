# 贡献指南

## 开发环境

```bash
# Rust（1.75+）
rustup target add x86_64-unknown-linux-musl   # 可选，构建静态产物用

# Python（3.11+）
cd adapters/core && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Windows 上构建需要 MSVC 工具链：

```powershell
$vc = 'C:\Program Files\Microsoft Visual Studio\...\VC\Auxiliary\Build\vcvars64.bat'
cmd /c "`"$vc`" >nul 2>&1 && cargo build --target x86_64-pc-windows-msvc"
```

## 跑测试

```bash
# Rust 全量
cargo test --workspace

# 适配器
cd adapters/core && .venv/bin/pytest tests/ -q
```

### Linux / WSL 上必须清代理

如果环境里有 `HTTP_PROXY` / `HTTPS_PROXY`，测试会**随机失败**，且每次失败的用例都不一样。

原因：`NO_PROXY` 常写成 `127.*`，而 reqwest 按 host 字面比较，`127.0.0.1` 匹配不上 `127.*`。mock LLM 的本地回环请求被塞进代理，得到 502。

```bash
env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy \
    NO_PROXY="localhost,127.0.0.1,::1" no_proxy="localhost,127.0.0.1,::1" \
    cargo test --workspace
```

`scripts/verify-linux.sh` 已内置这段清理。

### `jarvis-brain` 用串行跑

`jarvis-brain` 的 mock LLM 用真实 TCP 服务器。并行跑时高并发下会偶发丢请求：

```bash
cargo test -p jarvis-brain -- --test-threads=1
```

## 分层约定

改动前先确认自己在哪一层：

| 层 | 目录 | 依赖方向 | 能不能依赖别人 |
|---|---|---|---|
| 内核 | `crates/*/src/kernel/` | 只依赖 `plugin/` 的 trait | ❌ 不认识任何具体实现 |
| 抽象 | `crates/*/src/plugin/` | 不依赖 `builtin/`、不依赖 `kernel/` | ❌ 只定义契约 |
| 适配 | `crates/*/src/builtin/` | 依赖 `plugin/` 和现有实现 | ✅ |
| 现有实现 | `crates/jarvis-brain/src/{llm,memory,persona,team}/` 等 | 不依赖 `plugin/` | ✅ |

**依赖方向必须单向**：`kernel → plugin ← builtin → 现有实现`。

违反会导致「换个上层框架就得改实现层」。

## 加新能力

三条路径，看你要加什么：

| 想加什么 | 读哪份文档 |
|---|---|
| 新 LLM / 记忆后端 / 语音服务 | [docs/PLUGIN-BRAIN.md](docs/PLUGIN-BRAIN.md) |
| 新执行方式（HTTP / 容器 / 远程节点） | [docs/PLUGIN-EXEC.md](docs/PLUGIN-EXEC.md) |
| 新消息平台（Discord / 飞书 / …） | [docs/PLUGIN-ADAPTER.md](docs/PLUGIN-ADAPTER.md) |

## 提交前检查

1. `cargo test --workspace` 全绿
2. `cargo build --workspace` 零警告
3. `cd adapters/core && .venv/bin/pytest tests/ -q` 全绿
4. 没有 `TODO` / `unimplemented!()` 残留
5. 新代码有对应测试

## 代码风格

- **中文注释**，解释「为什么」而不是「做什么」
- 踩过的坑写进注释，注明症状和根因
- 不写裸 `TODO`；做不了的事写清「第一版不做 + 原因 + 将来怎么补」

## 安全

- 不要提交真实密钥、内网 IP、个人路径
- 示例配置用 `YOUR_KEY_HERE` / `api.example.com` 这类占位符
- 提交前跑一次：

```bash
git grep -nE "sk-[a-zA-Z0-9]{20,}|[0-9]{9,10}:AA[a-zA-Z0-9_-]{30,}" 
```
