# Windows / Linux 双平台评估

> 2026-12-04 实证扫描
> 结论先说：**代码层面已经基本跨平台，缺的是构建产物和少量细节补丁。**

---

## 一、现有平台适配（已做对的）

### 1.1 平台分支全部用运行时 `cfg!`，没有硬编码

扫描结果：**24 处 `cfg!(windows)`，0 处 `#[cfg(target_os)]`，0 处平台特定 API（`winapi`/`libc::`）**。

这个选择是对的：
- `cfg!` 是运行时布尔，两套代码都编译进去，二进制不变但**同一份源码通吃**
- 只有一处需要在编译期分离（见 3.2）

### 1.2 关键抽象都做了双实现

| 位置 | Windows | Unix |
|---|---|---|
| `process.rs:373` 测试命令 | `cmd /c echo hi` | `echo hi` |
| `process.rs:384` 长命令 | `cmd /c ping -n 10` | `sh -c sleep 10` |
| `runner.rs:637` 进程树终止 | `taskkill /F /T /PID` | `pkill -TERM -P` |
| `server.rs:533` shell 名单 | cmd/powershell/pwsh | sh/bash/zsh/dash/fish |
| `server.rs:543` 内建命令表 | 44 个（dir/copy/del…） | 22 个（export/source/test…） |
| `sandbox.rs:199` 名字比较 | 大小写不敏感 + 去 `.exe` | 大小写敏感 |
| `orchestrator.rs:539` 提示词 | `dir /b、type` | `ls、cat` |
| `lib.rs:80` 握手自报 | `["cmd","powershell"]` | `["sh","bash"]` |

### 1.3 依赖层面已经跨平台

```toml
reqwest = { features = ["rustls-tls"], default-features = false }  # 不用 native-tls
rusqlite = { features = ["bundled"] }                               # 内置 SQLite C 源码
```

**两个都是刻意选的**：
- `rustls` 纯 Rust 实现 TLS，不依赖系统 OpenSSL —— Linux 上省掉 `libssl-dev`
- `bundled` SQLite 自带 C 源码编译，不依赖系统 `libsqlite3` —— 版本一致，避免发行版差异

### 1.4 敏感的路径处理

`split_command_line` 里这段注释直指 Windows 经典坑：

```rust
/// `\` **只在**后面紧跟引号、空白或另一个 `\` 时才当转义符 ——
/// 否则 `C:\Tools\bin` 会被吃成 `C:Toolsbin`
```

而且 `main.rs:508` 已经处理了「`join(".")` 产生 `A:\DSH\jarvis\.`」这个实测踩过的坑。

---

## 二、真正的缺口

### 缺口 1：没有 Linux 构建产物（最关键）

```
已安装 target：x86_64-pc-windows-gnu、x86_64-pc-windows-msvc
缺：x86_64-unknown-linux-gnu
本机无交叉编译工具链（无 x86_64-linux-gnu-gcc、无 cross）
WSL 不可用
```

**三条路**：

| 方案 | 做法 | 优点 | 缺点 |
|---|---|---|---|
| **A. GitHub Actions** | 推代码，CI 自动出 Linux 二进制 | 零本地环境，产物可靠 | 需要仓库 |
| **B. Docker + cross** | `cross build --target x86_64-unknown-linux-gnu` | 本地可控 | 需要 Docker（本机有） |
| **C. 目标机编译** | 直接在 Linux 上 `cargo build` | 最简单可靠 | 需要一台 Linux 机 |

**本机有 Docker**（前面列过 new-api、postgres 等容器），所以 **B 可行**。

### 缺口 2：`c-native` feature 在 Linux 上要单独验证

`jarvis-cvec` 的 C 后端只在 `--features c-native` 时编译，用的是 w64devkit 的 gcc。**Linux 上必须用系统的 gcc/clang**，而且：

- `-march=native` 会在不同 CPU 上产出不同指令集，**不能用于分发**
- `-ffp-contract=off` 必须保留（代理已验证：去掉会让 FMA 路径产生不同的浮点结果）

### 缺口 3：`looks_like_prose` 的启发式需要微调

```rust
let has_path_sep = t.contains('/') || t.contains('\\');
```

Unix 上 `/` 出现在**绝对路径开头**很常见，但也会出现在「和/或」这种中文表达里。不过实际影响小（中文占比 40% 那条才是主判据），可以不改。

### 缺口 4：配置文件路径约定

`config_file.rs` 已经把相对路径解析到「配置文件所在目录」，这条在 Linux 上同样成立。但有个细节：

- Windows 上 `jarvis.toml` 放 `C:\ProgramData\jarvis\`
- Linux 上习惯放 `/etc/jarvis/`
- 用户级配置 Windows 是 `%APPDATA%`，Linux 是 `~/.config/`

现在的实现**不查这些标准位置**，只认 `--config` 显式指定或 cwd 下的 `jarvis.toml`。跨平台部署时这是个体验缺口。

### 缺口 5：日志与数据目录的默认位置

```rust
// main.rs 默认
data_dir default_value = "./jarvis-data"
```

Linux 上服务化部署时，`./jarvis-data` 取决于启动时的 cwd（systemd 下常是 `/`），会写到意外的位置。

---

## 三、必须改的（按优先级）

### 3.1 优先级 P0：加 XDG / ProgramData 路径探测

```rust
/// 按平台习惯找配置和数据目录。
///
/// 顺序（第一个存在即用）：
///   1. 显式 --config / --data-dir
///   2. 环境变量 JARVIS_CONFIG / JARVIS_DATA_DIR
///   3. 平台标准位置：
///      Windows: %PROGRAMDATA%\jarvis\  →  %APPDATA%\jarvis\
///      Linux:   /etc/jarvis/           →  ~/.config/jarvis/
///   4. 当前目录（开发用）
```

**为什么重要**：systemd 服务的 `WorkingDirectory` 常是 `/`，`./jarvis-data` 会写到根目录（权限还可能不够）。

### 3.2 优先级 P1：`c-native` 的编译期分离

现在 `build.rs` 只在 feature 打开时调 `cc`，这是对的。但要在文档里写清：

```bash
# Linux 分发构建（不能用 -march=native）
CC=gcc CFLAGS="-O3 -ffp-contract=off" cargo build --release --features c-native
```

**不能加 `-march=native`** —— 那是「在构建机上最优」，分发到别的 CPU 可能非法指令。

### 3.3 优先级 P2：systemd unit 示例

Linux 上要跑成服务，需要：

```ini
[Unit]
Description=Jarvis Agent
After=network-online.target

[Service]
Type=simple
User=jarvis
WorkingDirectory=/var/lib/jarvis
ExecStart=/usr/local/bin/jarvis run --config /etc/jarvis/jarvis.toml
Restart=on-failure
RestartSec=5

# 安全加固
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/var/lib/jarvis

[Install]
WantedBy=multi-user.target
```

Windows 对应的是 NSSM 或 `sc.exe create`，或者直接跑成一个 Windows Service（需要 `windows-service` crate）。

### 3.4 优先级 P3：路径分隔符的归一化

`main.rs:508` 已在 `trim_end_matches("\\.")`，但建议统一用 `Path::components()` 归一化，避免手写字符串处理。

---

## 四、不该改的（现在这样是对的）

### 4.1 不要用 `#[cfg(target_os)]` 分离整块逻辑

现在用 `cfg!` 运行时分支，代价是二进制里带两套代码（几 KB），收益是**一份源码单次编译**。改成 `#[cfg]` 会让 CI 必须跑两次编译，且容易出现「Windows 能编 Linux 编不过」。

### 4.2 不要把 shell 包装做成配置项

现在的策略是「自动识别内建命令 → 包 shell」。如果做成配置（`use_shell: bool`），用户配错了会得到 `program not found` 这种难查的错误。**自动识别更安全**。

### 4.3 不要为了跨平台牺牲 `bundled` SQLite

`bundled` 会让编译慢 30 秒，但换来「不依赖发行版 sqlite 版本」。Linux 各发行版的 sqlite 版本差异很大（Debian 11 是 3.34，Ubuntu 24.04 是 3.45），FTS5 支持情况不同。**这个代价值得付**。

---

## 五、具体执行方案

### 步骤 1：本地加 Linux target（10 分钟）

```powershell
rustup target add x86_64-unknown-linux-gnu
```

然后编译（只验语法，不链接）：

```powershell
cargo check --target x86_64-unknown-linux-gnu
```

这一步能抓出 90% 的跨平台编译错误（比如用了 Windows 专属 API）。

### 步骤 2：用 Docker 出真正的 Linux 二进制（30 分钟）

```powershell
docker run --rm -v ${PWD}:/src -w /src `
  messense/rust-musl-cross:x86_64-musl `
  cargo build --release --target x86_64-unknown-linux-musl
```

**用 musl 而不是 glibc**：静态链接，一个文件拷到任何 Linux 都能跑，不用管 glibc 版本。

产物：`target/x86_64-unknown-linux-musl/release/jarvis`，约 5-8 MB。

### 步骤 3：在 Linux 上跑测试（1 小时）

必须验证的：

1. `jarvis doctor` 全绿
2. `jarvis wired` 接线自检通过
3. `jarvis chat` 能对话
4. **内建命令包装正确**（`echo hi` → `sh -c "echo hi"`）
5. **进程树终止用 `pkill`** 能杀掉嵌套进程
6. **路径大小写敏感**（`/tmp/File` 和 `/tmp/file` 是两个）

### 步骤 4：CI 固化（可选）

`.github/workflows/build.yml`：

```yaml
strategy:
  matrix:
    include:
      - os: windows-latest
        target: x86_64-pc-windows-msvc
      - os: ubuntu-latest
        target: x86_64-unknown-linux-musl
```

---

## 六、风险清单

| 风险 | 严重度 | 说明 |
|---|---|---|
| **没有 Linux 二进制** | 高 | 现在只有 Windows 的 |
| `c-native` 未在 Linux 验证 | 中 | 浮点一致性只在 Windows 验过 |
| 配置路径不查标准位置 | 中 | systemd 下会写到意外目录 |
| `looks_like_prose` 中文占比判据 | 低 | Unix 路径含 `/` 可能误判 |
| `pkill -P` 只杀直接子进程 | 低 | 已用两轮循环覆盖嵌套 |
| 测试依赖 `cmd`/`ping`/`taskkill` | 低 | 都有 Unix 分支，但未实测 |

---

## 七、一句话结论

**代码已经跨平台，缺的是构建和打包。**

`cfg!` 运行时分支、`rustls`、`bundled` SQLite、双 shell 实现、双进程树终止 —— 这些该做的都做了。

剩下三件事：

1. **加 Linux target 跑 `cargo check`** —— 10 分钟，能抓出编译期问题
2. **Docker 出 musl 静态二进制** —— 30 分钟，一个文件通用
3. **Linux 上跑一遍真测试** —— 1 小时，验证内建命令和进程终止

要我现在开始做第 1 步吗？`cargo check --target x86_64-unknown-linux-gnu` 是纯本地操作，不碰任何东西。
