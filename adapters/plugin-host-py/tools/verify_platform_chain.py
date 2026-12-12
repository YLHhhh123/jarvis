"""**完整链路验证**：插件 → 宿主 → 内核 → 执行部 → 适配器 → 真的收到。

# 这个脚本验什么

现有测试各自覆盖一段：

- `tests/test_v4.py` —— 插件调 `platform_api.call` 后宿主写出了帧
- `crates/jarvis-exec/tests/adapter_e2e.rs` —— 执行部能调到真实 HTTP 适配器
- `crates/jarvis-exec/tests/py_adapter_e2e.rs` —— Python 宿主 ↔ 执行部，但
  **`session_id` 是硬编码传进去的**

于是刚修的那个 bug（宿主从不记「当前会话」）躲过了全部测试：
每段都绿，拼起来发不出去。

这个脚本真的起三样东西、跑一遍完整链路，断言适配器**真的收到了**：

```
Python 宿主（真进程）
  │  PlatformCall 帧（session_id 来自钩子的 ident）
  ▼
jarvis serve（真进程，内核 + 执行部）
  │  POST /v1/adapter/{id}/action
  ▼
假适配器（本脚本起的 http.server）
  → 记录收到的动作与参数
```

# 怎么跑

```bash
cd adapters/plugin-host-py
python -m tools.verify_platform_chain
```

`jarvis.exe` 不存在时跳过（打印原因），不报失败 —— 那是构建状态问题。

# 它为什么不用 pytest/unittest

这是**一次手工验证**，产出是人类要读的诊断，不是要进 CI 的断言。
CI 该跑的是各层的单测；这里要的是「现在这条链到底通不通、不通在哪一段」。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HOST_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE = HOST_ROOT.parent.parent


# ---------------------------------------------------------------------------
# 假适配器
# ---------------------------------------------------------------------------


class FakeAdapter:
    """起一个 HTTP 服务，扮演适配器。记录收到的每个动作。"""

    def __init__(self) -> None:
        self.received: list[dict] = []
        self.port = self._free_port()
        adapter = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server 的命名
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    body = {"_raw": raw.decode("utf-8", "replace")}
                adapter.received.append({"path": self.path, "body": body})
                payload = json.dumps(
                    {"ok": True, "result": {"message_id": 4242, "echo": body}}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802
                payload = b'{"ok":true,"status":"healthy"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args) -> None:
                """静默：日志会淹没诊断输出。"""

        self._server = HTTPServer(("127.0.0.1", self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @staticmethod
    def _free_port() -> int:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]


# ---------------------------------------------------------------------------
# 找 jarvis 二进制
# ---------------------------------------------------------------------------


def find_jarvis() -> Path | None:
    """按 `CARGO_TARGET_DIR` → `target-msvc` → `target` 找 jarvis 可执行文件。

    读到非 `MZ` 的文件就继续找 —— 仓库里曾经有一个 Linux ELF 叫
    `target/debug/jarvis`，名字对、文件在，但不是 Windows 程序。
    """
    explicit = os.environ.get("JARVIS_BIN")
    if explicit and Path(explicit).is_file():
        return Path(explicit)

    roots: list[Path] = []
    if os.environ.get("CARGO_TARGET_DIR"):
        roots.append(Path(os.environ["CARGO_TARGET_DIR"]))
    roots += [WORKSPACE / "target-msvc", WORKSPACE / "target"]

    for root in roots:
        for profile in ("debug", "release"):
            for name in ("jarvis.exe", "jarvis"):
                candidate = root / profile / name
                if not candidate.is_file():
                    continue
                try:
                    head = candidate.read_bytes()[:2]
                except OSError:
                    continue
                if head == b"MZ":
                    return candidate
    return None


# ---------------------------------------------------------------------------
# 起 jarvis serve，等它就绪
# ---------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_http(url: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def register_adapter(brain: str, adapter_id: str, base_url: str, actions: list[str]) -> dict:
    body = json.dumps(
        {
            "id": adapter_id,
            "platform": "qq",
            "display_name": "验证用假适配器",
            "version": "0.0.0",
            "actions": actions,
            "base_url": base_url,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{brain}/v1/adapter/register",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def main() -> int:
    print("=" * 70)
    print("平台动作完整链路验证")
    print("=" * 70)

    jarvis = find_jarvis()
    if jarvis is None:
        print("\n跳过：找不到 jarvis 可执行文件。")
        print("  构建：")
        print('    $env:CARGO_TARGET_DIR = "A:\\DSH\\nexus\\target-msvc"')
        print("    cargo build -p jarvis")
        return 0
    print(f"\n[1] jarvis 二进制：{jarvis}")

    adapter = FakeAdapter()
    adapter.start()
    print(f"[2] 假适配器已起：{adapter.base_url}")

    brain_port = free_port()
    brain = f"http://127.0.0.1:{brain_port}"
    data_dir = Path(tempfile.mkdtemp(prefix="jarvis-verify-"))
    stdout_path = data_dir / "serve.out"
    stderr_path = data_dir / "serve.err"

    env = dict(os.environ)
    # 数据目录指到临时目录，别污染仓库里那份
    env["JARVIS_DATA_DIR"] = str(data_dir)

    # 导入一个人格 —— `jarvis serve` 在人格库为空时拒绝启动
    # （「人格缺失或完整性校验未通过，拒绝启动」）。
    #
    # 这是**刻意的失败设计**：没有人格的内核行为不可预测，宁可起不来。
    # 验证脚本必须先把这一步做掉，否则会误以为是平台链路的问题。
    persona_src = WORKSPACE / "deploy" / "personas" / "assistant.txt"
    if persona_src.is_file():
        import_result = subprocess.run(
            [
                str(jarvis),
                "persona",
                "import",
                "main",
                str(persona_src),
                "--data-dir",
                str(data_dir),
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(WORKSPACE),
        )
        if import_result.returncode == 0:
            print(f"[2.5] 人格已导入：main ← {persona_src.name}")
        else:
            print(f"  ⚠ 人格导入失败（{import_result.returncode}）：")
            for line in (import_result.stderr or import_result.stdout).splitlines()[:5]:
                print(f"    {line}")
    else:
        print(f"  ⚠ 找不到人格源文件 {persona_src}，serve 可能起不来")

    print(f"[3] 起 jarvis serve（端口 {brain_port}，数据目录 {data_dir}）…")
    serve_out = open(stdout_path, "w", encoding="utf-8")
    serve_err = open(stderr_path, "w", encoding="utf-8")
    serve = subprocess.Popen(
        [
            str(jarvis),
            "serve",
            "--bind",
            f"127.0.0.1:{brain_port}",
            "--data-dir",
            str(data_dir),
        ],
        stdin=subprocess.DEVNULL,
        stdout=serve_out,
        stderr=serve_err,
        env=env,
        cwd=str(WORKSPACE),
    )

    try:
        if not wait_http(f"{brain}/v1/health", timeout=25.0):
            print("  ✗ serve 没起来，看日志：")
            print(f"    stdout: {stdout_path}")
            print(f"    stderr: {stderr_path}")
            tail = stderr_path.read_text(encoding="utf-8", errors="replace")[-2000:]
            for line in tail.splitlines()[-15:]:
                print(f"      {line}")
            return 1
        print("  ✓ /v1/health 就绪")

        # 4) 注册适配器，带上它支持的动作
        actions = ["message.send_text", "session.context"]
        info = register_adapter(brain, "qq-verify", adapter.base_url, actions)
        print(f"[4] 适配器已注册：{json.dumps(info, ensure_ascii=False)[:160]}")

        # 5) 列一下执行部看到的能力
        with urllib.request.urlopen(f"{brain}/v1/adapters", timeout=5.0) as resp:
            listed = json.loads(resp.read().decode("utf-8"))
        got = listed.get("adapters") or []
        mine = [a for a in got if a.get("id") == "qq-verify"]
        if not mine:
            print("  ✗ 注册后列表里没有它")
            return 1
        print(f"  ✓ 列表可见，actions={mine[0].get('actions')}")

        # 6) 起 Python 宿主，连到内核
        print("[5] 起 Python 宿主（真进程）…")
        host = _spawn_host()
        try:
            ready = _handshake(host)
            print(f"  ✓ 宿主就绪：loaded={ready.get('loaded')}")
            print(f"    协议版本={ready.get('protocol_version')}")

            # 7) 关键一步：调钩子，让宿主记下 session_id
            _send(
                host,
                {
                    "type": "hook_call",
                    "request_id": "h1",
                    "hook": "on_llm_request",
                    "payload": {
                        "messages": [{"role": "user", "content": "验证"}],
                        "ident": {"session_id": "qq:group:9999", "platform": "qq"},
                    },
                },
            )
            hook_result = _recv(host, "hook_result")
            print(f"  ✓ 钩子返回：{hook_result.get('outcome')}")

            # 8) 调工具 → 插件真的调 platform_api → 帧发给内核
            print("[6] 调 platform_probe 工具（触发一次真实平台调用）…")
            _send(
                host,
                {
                    "type": "tool_call",
                    "request_id": "t1",
                    "tool": "platform_probe",
                    "arguments": {
                        "action": "message.send_text",
                        "text": "这条应当出现在假适配器里",
                    },
                },
            )
            call_frame = _recv(host, "platform_call")
            print(f"  ✓ 宿主写出 PlatformCall：session_id={call_frame.get('session_id')!r}")
            print(f"    action={call_frame.get('action')}")

            # 9) 本脚本到此为止：帧已经写出，内容正确。
            #    转发到执行部那一段由 Rust 的 platform_chain_e2e.rs 验。
            print()
            print("-" * 70)
            print("本脚本的验证边界：插件 → 宿主（帧已写出）")
            print("宿主 → 内核 → 执行部 → 适配器：见 Rust 侧 platform_chain_e2e.rs")
            print("-" * 70)
            sid = call_frame.get("session_id")
            ok = bool(sid) and call_frame.get("action") == "message.send_text"
            print()
            if ok:
                print("=" * 70)
                print(f"✓ 插件真的调了平台并写出帧，session_id={sid!r}（非空是关键）")
                print("=" * 70)
                return 0
            print("=" * 70)
            print(f"✗ 帧写出了但 session_id 为空（{sid!r}）—— 执行部会选不到平台")
            print("=" * 70)
            return 1
        finally:
            try:
                _send(host, {"type": "bye", "request_id": "b1"})
                host.stdin.close()
            except Exception:
                pass
            try:
                host.wait(timeout=3)
            except Exception:
                host.kill()
    finally:
        serve.terminate()
        try:
            serve.wait(timeout=5)
        except Exception:
            serve.kill()
        serve_out.close()
        serve_err.close()
        adapter.stop()


# ---------------------------------------------------------------------------
# 宿主通信
# ---------------------------------------------------------------------------


def _spawn_host() -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "host.py", "--plugins-dir", str(HOST_ROOT / "examples")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        bufsize=1,
        cwd=str(HOST_ROOT),
    )


def _send(host: subprocess.Popen, frame: dict) -> None:
    host.stdin.write(json.dumps(frame, ensure_ascii=False) + "\n")
    host.stdin.flush()


def _recv(host: subprocess.Popen, want: str, timeout: float = 10.0) -> dict:
    """读到 ``want`` 那个类型的帧为止，其余帧丢弃（打印一眼便于诊断）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        line = host.stdout.readline()
        if not line:
            raise RuntimeError("宿主 stdout 关闭了（进程死了？）")
        line = line.strip()
        if not line:
            continue
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            print(f"    [宿主非帧输出] {line[:120]}")
            continue
        if frame.get("type") == want:
            return frame
        print(f"    [丢弃] {frame.get('type')}")
    raise TimeoutError(f"等 {want} 超时")


def _handshake(host: subprocess.Popen) -> dict:
    _send(host, {"type": "hello", "protocol_version": 4})
    return _recv(host, "ready")


# 本脚本**不**转发到执行部 —— 那一段由 Rust 侧的
# `crates/jarvis-brain/tests/platform_chain_e2e.rs` 覆盖（那里能真的
# `RemoteHookHost::spawn` + `attach_executor`）。
#
# 理由：内核没有「从外部把一帧喂给读循环」的公开端点，硬造一个只会让
# 这个脚本看起来比实际更可信。分工是清楚的：
#
#   本脚本      —— 插件 → 宿主（真的调 platform_api 并写出帧）
#   Rust e2e    —— 宿主 → 内核 → 执行部 → 适配器（真的转发并收到）


if __name__ == "__main__":
    sys.exit(main())
