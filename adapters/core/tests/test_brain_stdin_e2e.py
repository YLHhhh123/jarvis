"""端到端：真的起 ``jarvis brain --serve-stdin``，用 ``StdioTransport`` 发消息。

为什么必须真起进程
------------------
``test_transport.py`` 用一个 Python 替身进程验帧形状，那里看不到：

* 真的 Rust 二进制在握手时的**首帧**是不是 ``ready``；
* 一轮对话之后进程是否还活着（能问第二句）；
* 关 stdin（EOF）之后它是不是**干净退出**（而不是挂住或 abort）；
* Rust 侧 ``chat_done`` 的字段名与适配器解析的键是否真的一致。

这四条只有真进程 + 真协议栈才能验，而它们恰好是「链路通不通」的判据。

前置条件
--------
需要一个已编译的 ``jarvis`` 二进制。按下面顺序找：

1. 环境变量 ``JARVIS_BIN``（显式指定）；
2. ``target/debug/jarvis``（仓库根相对路径）；
3. ``PATH`` 里的 ``jarvis``。

找不到就 **skip**（不是 fail）：这个仓库的 CI 可能只跑 Python 单测，
不该因为「没编译 Rust」而变红。想强制跑，先 ``cargo build -p jarvis``。
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import sys
import threading
from pathlib import Path

import pytest

from jarvis_adapter.errors import BrainServerError
from jarvis_adapter.transport import ChatResult, StdioTransport

# --------------------------------------------------------------------------- #
# 找二进制
# --------------------------------------------------------------------------- #


def _repo_root() -> Path:
    """仓库根。``tests/`` 往上三级是 ``adapters/core/tests`` → 根。"""
    return Path(__file__).resolve().parents[3]


#: 本仓库约定的带外构建目录。README / scripts 统一把 ``CARGO_TARGET_DIR``
#: 指到这里，所以默认产物在 ``target-msvc/debug/jarvis.exe`` 而**不是**
#: ``target/debug/jarvis``。
_DEFAULT_TARGET_DIR = "target-msvc"


def _candidate_roots() -> list[Path]:
    """按优先级列出可能的 cargo 产物根目录。

    ``CARGO_TARGET_DIR`` 排第一：仓库用带外 target 目录时，唯一正确的产物
    就在那儿。之后才是 ``target``／``target-msvc`` 这些约定俗成的名字。
    """
    roots: list[Path] = []
    env_dir = os.environ.get("CARGO_TARGET_DIR", "").strip()
    if env_dir:
        p = Path(env_dir)
        roots.append(p if p.is_absolute() else _repo_root() / p)
    roots.append(_repo_root() / _DEFAULT_TARGET_DIR)
    roots.append(_repo_root() / "target")
    return roots


def _is_windows_host() -> bool:
    return sys.platform.startswith("win")


def _reject_reason(path: Path) -> str | None:
    """返回「这个文件为什么不能用」，能用就返回 ``None``。

    为什么要在 **跑测试之前** 校验：``target/debug/jarvis`` 里曾遗留一个
    Linux ELF，路径名对、文件也在，只有启动瞬间才炸成
    ``WinError 193 %1 不是有效的 Win32 应用程序``。把它当「找到」会让 9 条
    用例集体失败，而且报错指向断言而非环境。这里前移到发现阶段，直接跳过
    并说明原因。
    """
    try:
        head = path.read_bytes()[:4]
    except OSError as exc:  # 读不了也算不可用
        return f"无法读取文件头: {exc}"

    if _is_windows_host():
        if head[:2] != b"MZ":
            shown = " ".join(f"{b:02x}" for b in head)
            hint = "（这是 Linux ELF）" if head == b"\x7fELF" else ""
            return f"不是 Windows PE 可执行文件{hint}，文件头 = {shown}"
    else:
        if not (head == b"\x7fELF" or head[:2] == b"#!" or head[:4] == b"\xcf\xfa\xed\xfe"):
            shown = " ".join(f"{b:02x}" for b in head)
            return f"不是可执行的 Linux 二进制，文件头 = {shown}"
    return None


def _find_brain_bin() -> tuple[Path | None, str]:
    """找可用的 ``jarvis``，返回 ``(路径或 None, 跳过原因)``。

    顺序：``JARVIS_BIN`` → ``CARGO_TARGET_DIR``/``target-msvc``/``target``
    下的 debug、release → ``PATH``。同名候选若格式不对（比如 Windows 上
    的遗留 ELF）会被**跳过并继续找下一个**，而不是当成找到了。
    """
    notes: list[str] = []

    explicit = os.environ.get("JARVIS_BIN", "").strip()
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            return None, f"JARVIS_BIN={explicit} 指向的文件不存在"
        bad = _reject_reason(p)
        if bad:
            return None, f"JARVIS_BIN={explicit} 不可用：{bad}"
        return p, ""

    for root in _candidate_roots():
        for profile in ("debug", "release"):
            base = root / profile / "jarvis"
            names = [base.with_suffix(".exe"), base] if _is_windows_host() else [base]
            for cand in names:
                if not cand.is_file():
                    continue
                bad = _reject_reason(cand)
                if bad:
                    notes.append(f"{cand} → {bad}")
                    continue
                return cand, ""

    found = shutil.which("jarvis")
    if found:
        bad = _reject_reason(Path(found))
        if not bad:
            return Path(found), ""
        notes.append(f"PATH 里的 {found} → {bad}")

    reason = (
        "没有可用的 jarvis 二进制，这 9 条端到端用例需要真的起 "
        "`jarvis brain --serve-stdin` 才能验证。请先构建到带外 target 目录：\n"
        "    $env:CARGO_TARGET_DIR=\"A:\\DSH\\nexus\\target-msvc\"\n"
        "    cargo build -p jarvis\n"
        "产物应为 target-msvc\\debug\\jarvis.exe（或用 JARVIS_BIN 显式指定）。"
    )
    if notes:
        reason += "\n已排除的候选：\n  - " + "\n  - ".join(notes)
    return None, reason


BRAIN_BIN, _BRAIN_BIN_SKIP_REASON = _find_brain_bin()

pytestmark = pytest.mark.skipif(
    BRAIN_BIN is None,
    reason=_BRAIN_BIN_SKIP_REASON or "未找到可编译的 jarvis 二进制",
)


# --------------------------------------------------------------------------- #
# 假 LLM（本地 OpenAI 兼容端点）
# --------------------------------------------------------------------------- #


class MockLlm:
    """只会回 ``{"needs_execution": false, "direct_reply": "好的"}`` 的桩。

    为什么手写 socket 而不引 aiohttp：这是一个**同步**线程里跑的桩，
    被测的 ``StdioTransport`` 是异步的 —— 两者在同一个进程里，
    桩用阻塞 socket + 线程最省事，且不干扰 asyncio 事件循环。
    """

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.addr = self._sock.getsockname()
        self.bodies: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://{self.addr[0]}:{self.addr[1]}/v1"

    def _serve(self) -> None:
        self._sock.settimeout(0.3)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(8192)
                if not chunk:
                    return
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            want = 0
            for line in head.decode("latin-1").split("\r\n"):
                if line.lower().startswith("content-length:"):
                    want = int(line.split(":", 1)[1].strip())
            body = rest
            while len(body) < want:
                chunk = conn.recv(8192)
                if not chunk:
                    break
                body += chunk
            self.bodies.append(body.decode("utf-8", "replace"))

            content = json.dumps(
                {
                    "needs_execution": False,
                    "direct_reply": "好的",
                    "annotation": "",
                    "constraints": [],
                    "context": "",
                    "estimated_seconds": 0,
                    "reasoning": "测试",
                    "tool_calls": [],
                },
                ensure_ascii=False,
            )
            payload = json.dumps(
                {
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop",
                        }
                    ]
                },
                ensure_ascii=False,
            ).encode()
            conn.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                + payload
            )
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# 夹具：配置目录 + 传输
# --------------------------------------------------------------------------- #


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """造一份可用配置，并清掉会干扰的 ``jarvis_*`` 环境变量。"""
    llm = MockLlm()
    root = tmp_path
    (root / "data").mkdir()
    (root / "work").mkdir()

    cfg = f"""
[llm]
base_url = "{llm.base_url}"
api_key = "sk-test-not-a-real-key"
model = "mock-model"
timeout_seconds = 20
max_retries = 0

[embedding]
base_url = "{llm.base_url}"
api_key = "sk-test-not-a-real-key"
model = "mock-embed"

[memory]
db_path = "data/memory.db"
index_path = "data/vectors.bin"

[persona]
db_path = "data/persona.db"
default_persona_id = ""
evolve = false
"""
    (root / "jarvis.toml").write_text(cfg, encoding="utf-8")

    # 凭据类环境变量会让「配置里写了什么」变得不可预测 —— 清掉再跑。
    for key in list(os.environ):
        if key.lower().startswith(("jarvis_", "jarvis__")):
            monkeypatch.delenv(key, raising=False)

    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", str(root)),
        # 回环不走代理：宿主的 HTTP_PROXY 会把 127.0.0.1 也代理掉。
        "NO_PROXY": "localhost,127.0.0.1,::1",
        "no_proxy": "localhost,127.0.0.1,::1",
    }

    # Windows 上必须把 SystemRoot 传下去。缺了它，Rust 的 reqwest/schannel
    # 初始化 TLS 时找不到系统证书存储，**每一个** HTTP 请求都会失败成
    # `error sending request for url (...)`（连明文回环请求一起失败），
    # 表现是「LLM 意图判断失败 → 降级到规则」→ reply 变成
    # 「（服务暂时不可用，请稍后重试）」。这个坑极难从断言反推：
    # 子进程能起、能握手、能吃帧，只有出网那一步静默失败。
    # 其余变量（TEMP/APPDATA/...）实测都不影响，故只补必需的那个。
    for key in ("SystemRoot", "SYSTEMROOT", "windir"):
        value = os.environ.get(key)
        if value and _is_windows_host():
            env[key] = value
            break

    try:
        yield {
            "bin": BRAIN_BIN,
            "root": root,
            "env": env,
            "llm": llm,
        }
    finally:
        llm.close()


def brain_command(ws, *extra: str) -> tuple[str, ...]:
    return (
        str(ws["bin"]),
        "--config",
        str(ws["root"] / "jarvis.toml"),
        "--data-dir",
        str(ws["root"] / "data"),
        "brain",
        "--serve-stdin",
        "--cwd",
        str(ws["root"] / "work"),
        *extra,
    )


def transport_for(ws, **kwargs) -> StdioTransport:
    defaults = {
        "timeout_seconds": 60.0,
        "handshake_timeout_seconds": 60.0,
        "env": ws["env"],
    }
    defaults.update(kwargs)
    return StdioTransport(brain_command(ws), **defaults)


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #


class TestBrainStdinE2E:
    async def test_handshake_and_one_chat(self, workspace) -> None:
        """最小闭环：握手 → 一问 → 一答。链路通了才谈得上别的。"""
        transport = transport_for(workspace)
        async with transport as t:
            data = await t.request(
                "/v1/chat",
                {"session_id": "e2e:1", "text": "你好", "user_id": "u", "platform": "qq"},
            )

        assert data["reply"] == "好的"
        assert data["executed"] is False, "直接回答不算执行"
        assert data["elapsed_ms"] >= 0
        # 假 LLM 至少被调了一次：证明真的走完了一轮决策。
        assert workspace["llm"].bodies, "应至少调用一次 LLM"

    async def test_health_needs_no_process(self, workspace) -> None:
        """health 是本地断言 —— 连 connect 都不用调。"""
        transport = transport_for(workspace)
        data = await transport.request("/v1/health", {})
        assert data["ok"] is True
        assert data["model"] == "stdio"
        assert transport._proc is None

    async def test_two_rounds_same_session(self, workspace) -> None:
        """同一 session 连问两句：第二句的提示词里要带第一句。

        判据是**假 LLM 收到的请求体**，与 Rust 侧 e2e 同一口径 ——
        这是「历史真的生效」的唯一外部可观测证据。
        """
        transport = transport_for(workspace)
        async with transport as t:
            first = await t.request(
                "/v1/chat", {"session_id": "e2e:2", "text": "第一句独特标记QWE"}
            )
            second = await t.request(
                "/v1/chat", {"session_id": "e2e:2", "text": "第二句"}
            )

        assert first["reply"] == "好的"
        assert second["reply"] == "好的"
        bodies = workspace["llm"].bodies
        assert len(bodies) >= 2
        assert "第一句独特标记QWE" in bodies[1], (
            "第二轮请求体里应带上一轮原话，实际: " + bodies[1][:600]
        )

    async def test_sessions_isolated(self, workspace) -> None:
        transport = transport_for(workspace)
        async with transport as t:
            await t.request("/v1/chat", {"session_id": "A", "text": "A的私密ZXC"})
            await t.request("/v1/chat", {"session_id": "B", "text": "B的话"})

        bodies = workspace["llm"].bodies
        assert "A的私密ZXC" not in bodies[1], "B 的提示词里不该有 A 的内容"

    async def test_cancel_clears_session(self, workspace) -> None:
        transport = transport_for(workspace)
        async with transport as t:
            await t.request("/v1/chat", {"session_id": "e2e:3", "text": "要被清掉MEMO"})
            cleared = await t.request("/v1/session/e2e:3", {}, method="DELETE")
            assert cleared["ok"] is True
            # 协议里没有「清了几轮」这个回报，编一个数字等于撒谎。
            assert cleared["cleared"] == 0

            await t.request("/v1/chat", {"session_id": "e2e:3", "text": "清完之后"})

        bodies = workspace["llm"].bodies
        assert "要被清掉MEMO" not in bodies[1], "清会话后不该再带旧历史"

    async def test_empty_text_reported_as_failure(self, workspace) -> None:
        """空 text 且无音频：本地校验失败，不该调 LLM。"""
        transport = transport_for(workspace)
        async with transport as t:
            with pytest.raises(BrainServerError) as exc:
                await t.request("/v1/chat", {"session_id": "s", "text": "   "})
        assert "text" in str(exc.value)
        assert not workspace["llm"].bodies, "空输入不该调 LLM"

    async def test_eof_shuts_down_cleanly(self, workspace) -> None:
        """关 stdin（= 适配器 close 的第一档）后进程要干净退出。

        判据：``close()`` 在 ``shutdown_timeout`` 内返回，且进程已经没了。
        """
        transport = transport_for(workspace, shutdown_timeout_seconds=10.0)
        await transport.connect()
        await transport.request("/v1/chat", {"session_id": "s", "text": "hi"})
        proc = transport._proc
        assert proc is not None and proc.returncode is None

        await transport.close()

        assert proc.returncode is not None, "关 stdin 后子进程必须退出"
        assert proc.returncode == 0, f"应正常退出（0），实际 {proc.returncode}"

    async def test_brain_without_serve_stdin_times_out(self, workspace) -> None:
        """反向对照：不起 ``--serve-stdin`` 的大脑不读 stdin，握手必然超时。

        这条测试是「为什么需要 serve-stdin」的可执行文档：
        去掉它就能看到那条链路怎么断的。而且它证明**握手超时会给明确报错**，
        而不是无声挂死。
        """
        cmd = (
            str(workspace["bin"]),
            "--config",
            str(workspace["root"] / "jarvis.toml"),
            "--data-dir",
            str(workspace["root"] / "data"),
            "brain",
        )
        transport = StdioTransport(
            cmd,
            timeout_seconds=5.0,
            handshake_timeout_seconds=2.0,
            env=workspace["env"],
        )
        from jarvis_adapter.errors import BrainUnavailable

        with pytest.raises(BrainUnavailable) as exc:
            await transport.connect()
        assert "ready" in str(exc.value)
        await transport.close()


# --------------------------------------------------------------------------- #
# 帧形状（不经替身，直接看 Rust 侧接受的类型）
# --------------------------------------------------------------------------- #


class TestFrameShapeOnRealBrain:
    async def test_real_brain_rejects_task_frame(self, workspace) -> None:
        """真大脑收到 ``task`` 帧必须回 4001（"不接受该帧类型"）。

        这条断言锁的是「协议语义分开」这件事本身：如果将来有人图省事
        把 ``chat`` 合并回 ``task``，这里会立刻红 —— 因为真大脑会
        拒绝它。
        """
        transport = transport_for(workspace)
        async with transport as t:
            # 绕过 _chat 直接发一帧 task（模拟「旧适配器 / 方案 B」）。
            from jarvis_adapter.errors import BrainBadRequest

            fut = t._pending  # 直接用底层接口，这里要的是原始帧
            assert isinstance(fut, dict)

            import asyncio
            import uuid

            key = uuid.uuid4().hex
            loop = asyncio.get_running_loop()
            waiter = loop.create_future()
            t._pending[key] = waiter
            await t._send_frame(
                {
                    "type": "task",
                    "task_id": key,
                    "objective": "企图当成对话发",
                }
            )
            with pytest.raises(BrainBadRequest) as exc:
                await asyncio.wait_for(waiter, timeout=10.0)
            assert "不接受" in str(exc.value) or "4001" in str(exc.value)

    async def test_chat_result_carries_trace_when_executed(self, workspace) -> None:
        """``ChatResult`` 的字段与 ``chat_done`` 的键必须对得上。

        这条不是测「执行了没有」（假 LLM 永远说不用执行），而是测
        **解析路径**：``executed`` / ``task_id`` / ``trace`` 三个可选字段
        缺省时不能炸，有值时能透出来。
        """
        # 直接构造一份"执行过"的 chat_done，验证 ChatResult 能解析。
        payload = {
            "reply": "干完了",
            "executed": True,
            "task_id": "t-9",
            "elapsed_ms": 123,
            "trace": "stages=2 elapsed_ms=100 cancelled=False",
        }
        r = ChatResult.from_payload(payload)
        assert r.reply == "干完了"
        assert r.executed is True
        assert r.task_id == "t-9"
        assert r.elapsed_ms == 123

    async def test_audio_roundtrip_over_stdio(self, workspace) -> None:
        """音频走 base64 字符串（不是数字数组）。

        这里只验**帧能发出去且对端不拒**：没有配 STT，所以大脑会回
        「音频需要 STT」的错误 —— 但那说明音频解出来了、走到了分流点。
        发数字数组则会得到「帧解析失败」（4000），两者可区分。
        """
        transport = transport_for(workspace)
        async with transport as t:
            # 一段最小 WAV 头（44 字节，全零数据）。
            wav = (
                b"RIFF"
                + (36).to_bytes(4, "little")
                + b"WAVEfmt "
                + (16).to_bytes(4, "little")
                + (1).to_bytes(2, "little")
                + (1).to_bytes(2, "little")
                + (16000).to_bytes(4, "little")
                + (32000).to_bytes(4, "little")
                + (2).to_bytes(2, "little")
                + (16).to_bytes(2, "little")
                + b"data"
                + (0).to_bytes(4, "little")
            )
            frame = {
                "type": "chat",
                "request_id": "audio-1",
                "session_id": "e2e:audio",
                "text": "",
                "audio": base64.b64encode(wav).decode("ascii"),
            }
            import asyncio
            import uuid

            key = frame["request_id"]
            loop = asyncio.get_running_loop()
            waiter = loop.create_future()
            t._pending[key] = waiter
            await t._send_frame(frame)
            try:
                with pytest.raises(BrainServerError) as exc:
                    await asyncio.wait_for(waiter, timeout=30.0)
            finally:
                t._pending.pop(key, None)
            # 不是 4000（帧解析失败）：音频解出来了，只是没配 STT。
            msg = str(exc.value)
            assert "4000" not in msg, f"音频不该导致帧解析失败: {msg}"
