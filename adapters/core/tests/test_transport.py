"""``transport.py``：传输抽象、HTTP 传输、stdio 传输、注册表。

测试策略
--------
- **HTTP 传输**用真的本地 aiohttp server（``conftest.MockJarvis``），
  不 patch aiohttp。理由同 ``test_brain.py``：patch 掉 ``ClientSession.post``
  之后，「路径/头/体到底发成了什么」和「重试时是不是真的又发了一次」都测不到。
- **stdio 传输**用一个真的 Python 子进程假装 ``jarvis brain``：
  它读 stdin 的 JSON Lines、按 ``jarvis-proto`` 的帧形状回写。
  用真进程而不是 mock 掉 ``create_subprocess_exec``，是因为要验证的正是
  「管道怎么建、EOF 怎么收、进程死了会不会挂死」—— 这三件事全在真进程上。
- **配置解析**走 ``load_config`` + 临时 TOML，验证配置到传输参数的整条路。
"""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from jarvis_adapter.brain import BrainClient, ChatResult
from jarvis_adapter.config import JarvisConfig, load_config
from jarvis_adapter.errors import (
    BrainBadRequest,
    BrainProtocolError,
    BrainServerError,
    BrainUnavailable,
)
from jarvis_adapter.transport import (
    BrainTransport,
    HttpTransport,
    StdioTransport,
    TransportRegistry,
    build_transport,
)

from .conftest import MockJarvis


# --------------------------------------------------------------------------- #
# 假大脑子进程
# --------------------------------------------------------------------------- #

#: 一个最小的 ``jarvis brain`` 替身：按 ``jarvis-proto`` 的帧形状收发。
#:
#: 模式（``argv[1]``）：
#: - ``normal``：正常握手 + 接单 + ``chat_done``
#: - ``reject``：握手正常，但所有对话都回 ``error`` 帧（code 4001）
#: - ``fail``：握手正常，对话回带 ``error`` 的 ``chat_done``
#: - ``exit_after_ready``：握手后立刻退出（模拟大脑崩了）
#: - ``silent``：什么都不回（模拟握手卡死）
#:
#: 注意这里发的是 ``chat`` / ``chat_done``，不是 ``task`` / ``done`` ——
#: 协议把「对话」和「派活」分成了两对帧（理由见 ``StdioTransport`` 的类文档）。
#: 这个替身同时也是「适配器发出去的帧形状对不对」的活断言：
#: 它只认 ``chat``，发 ``task`` 会落到 ``else`` 分支回 4002。
_MOCK_BRAIN = '''
import json
import sys

MODE = sys.argv[1] if len(sys.argv) > 1 else "normal"


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
    sys.stdout.flush()


if MODE == "silent":
    # 读完 stdin 就挂着，一个字都不回
    for _ in sys.stdin:
        pass
    sys.exit(0)

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        frame = json.loads(line)
    except ValueError:
        send({"type": "error", "code": 4001, "message": "bad json"})
        continue

    kind = frame.get("type")
    if kind == "hello":
        send({
            "type": "ready",
            "protocol_version": 1,
            "exec_version": "mock-brain-0.0.1",
            "capabilities": {"cancellable": True, "max_concurrent": 1},
        })
        if MODE == "exit_after_ready":
            sys.exit(3)
    elif kind == "chat":
        request_id = frame.get("request_id", "")
        if MODE == "reject":
            send({"type": "error", "request_id": request_id,
                  "code": 4001, "message": "会话已满"})
            continue
        if MODE == "fail":
            send({"type": "chat_done", "request_id": request_id, "text": "",
                  "executed": False, "error": "工具炸了", "elapsed_ms": 9})
        else:
            send({"type": "chat_done", "request_id": request_id,
                  "text": "收到: " + str(frame.get("text", "")),
                  "executed": True, "task_id": "t-1",
                  "trace": "stages=1 elapsed_ms=7 cancelled=False",
                  "elapsed_ms": 7})
    elif kind == "cancel":
        send({"type": "cancelled", "task_id": frame.get("task_id", ""),
              "completed_stages": ["run"]})
    else:
        send({"type": "error", "code": 4002, "message": "未知帧 " + str(kind)})
'''


@pytest.fixture
def mock_brain_script(tmp_path: Path) -> Path:
    """把假大脑写成文件，返回路径。"""
    path = tmp_path / "mock_brain.py"
    path.write_text(textwrap.dedent(_MOCK_BRAIN), encoding="utf-8")
    return path


def stdio_for(
    script: Path, mode: str = "normal", **kwargs: Any
) -> StdioTransport:
    defaults: dict[str, Any] = {"timeout_seconds": 5.0, "handshake_timeout_seconds": 5.0}
    defaults.update(kwargs)
    return StdioTransport((sys.executable, str(script), mode), **defaults)


# --------------------------------------------------------------------------- #
# 1. HttpTransport：路径 / 头 / 体
# --------------------------------------------------------------------------- #


class TestHttpTransportRequest:
    async def test_chat_path_headers_body(self, mock_Jarvis: MockJarvis) -> None:
        """chat 走 ``POST /v1/chat``，JSON 体字段与改造前一模一样。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "ok"}))
        transport = HttpTransport(
            mock_Jarvis.base_url, timeout_seconds=5.0, max_retries=0
        )
        async with transport as t:
            data = await t.request(
                "/v1/chat",
                {"session_id": "s1", "text": "hi", "user_id": "u", "platform": "qq"},
            )

        assert data["reply"] == "ok"
        call = mock_Jarvis.calls[0]
        assert call["method"] == "POST"
        assert call["path"] == "/v1/chat"
        assert call["headers"]["Content-Type"].startswith("application/json")
        assert json.loads(call["body"]) == {
            "session_id": "s1",
            "text": "hi",
            "user_id": "u",
            "platform": "qq",
        }

    async def test_health_uses_get(self, mock_Jarvis: MockJarvis) -> None:
        """health 必须发 GET，且不重试。"""
        mock_Jarvis.on("/v1/health", (200, {"ok": True, "version": "1.2.3"}))
        transport = HttpTransport(mock_Jarvis.base_url, max_retries=2)
        async with transport as t:
            data = await t.request("/v1/health", {}, method="GET")

        assert data["ok"] is True
        assert data["version"] == "1.2.3"
        assert mock_Jarvis.calls[0]["method"] == "GET"
        assert mock_Jarvis.call_count == 1

    async def test_delete_session_path(self, mock_Jarvis: MockJarvis) -> None:
        """``DELETE /v1/session/{id}`` 的 id 要原样进路径（含冒号）。"""
        mock_Jarvis.on("/v1/session/qq:group:1", (200, {"cleared": 4}))
        transport = HttpTransport(mock_Jarvis.base_url, max_retries=0)
        async with transport as t:
            data = await t.request("/v1/session/qq:group:1", {}, method="DELETE")

        assert data["cleared"] == 4
        assert mock_Jarvis.calls[0]["method"] == "DELETE"
        assert mock_Jarvis.calls[0]["path"] == "/v1/session/qq:group:1"


# --------------------------------------------------------------------------- #
# 2./3. 超时与重试
# --------------------------------------------------------------------------- #


class TestHttpTransportFailures:
    async def test_timeout_raises_unavailable(self) -> None:
        """读超时 → BrainUnavailable（4xx/5xx 之外的第三种失败）。"""
        async with MockJarvis() as server:
            server.delay = 1.0

            async def slow(_request: web.Request) -> web.Response:
                return web.json_response({"reply": "too late"})

            server.on("/v1/chat", slow)
            transport = HttpTransport(
                server.base_url, timeout_seconds=0.2, max_retries=0
            )
            async with transport as t:
                with pytest.raises(BrainUnavailable):
                    await t.request("/v1/chat", {"session_id": "s", "text": "t"})

    async def test_5xx_retries_then_succeeds(self, mock_Jarvis: MockJarvis) -> None:
        """5xx 可重试：前两次 503，第三次成功 → 总共 3 次尝试。"""
        state = {"n": 0}

        async def flaky(_request: web.Request) -> web.Response:
            state["n"] += 1
            if state["n"] < 3:
                return web.json_response({"error": "boom"}, status=503)
            return web.json_response({"reply": "finally"})

        mock_Jarvis.on("/v1/chat", flaky)
        transport = HttpTransport(
            mock_Jarvis.base_url,
            timeout_seconds=5.0,
            max_retries=2,
            retry_backoff=(0.0, 0.0),
        )
        async with transport as t:
            data = await t.request("/v1/chat", {"session_id": "s", "text": "t"})

        assert data["reply"] == "finally"
        assert mock_Jarvis.call_count == 3

    async def test_4xx_never_retried(self, mock_Jarvis: MockJarvis) -> None:
        mock_Jarvis.on("/v1/chat", (400, {"error": "bad"}))
        transport = HttpTransport(
            mock_Jarvis.base_url, max_retries=2, retry_backoff=(0.0, 0.0)
        )
        async with transport as t:
            with pytest.raises(BrainBadRequest):
                await t.request("/v1/chat", {"session_id": "s", "text": "t"})
        assert mock_Jarvis.call_count == 1


# --------------------------------------------------------------------------- #
# 4. StdioTransport：帧往返
# --------------------------------------------------------------------------- #


class TestStdioRoundTrip:
    async def test_handshake_and_chat(
        self, mock_brain_script: Path
    ) -> None:
        """hello→ready 握手；chat→chat_done；回复文字来自 ``text``。"""
        transport = stdio_for(mock_brain_script)
        async with transport as t:
            data = await t.request(
                "/v1/chat",
                {"session_id": "qq:1", "text": "你好", "user_id": "u", "platform": "qq"},
            )

        assert data["reply"] == "收到: 你好"
        assert data["executed"] is True
        assert data["task_id"] == "t-1"
        assert data["elapsed_ms"] == 7
        assert "stages=1" in data["trace"]

    async def test_sends_chat_frame_not_task_frame(
        self, mock_brain_script: Path
    ) -> None:
        """帧形状契约：必须是 ``chat`` + ``request_id``，不能是 ``task``。

        这条测试的存在意义：``task`` 的收帧方是执行部，它读到就会去沙箱里跑
        命令 —— 而用户只是打了句话。发错帧类型不会报错（两边都「成功」），
        所以只能靠断言帧本身来锁。
        """
        seen: list[dict[str, Any]] = []
        # 用一个只记录帧、按 chat 协议回的最小服务端，直接看发出去的字节。
        script = mock_brain_script.parent / "recording_brain.py"
        script.write_text(
            textwrap.dedent(
                '''
                import json, sys
                OUT = sys.argv[1]
                for line in sys.stdin:
                    line = line.strip()
                    if not line:
                        continue
                    frame = json.loads(line)
                    with open(OUT, "a", encoding="utf-8") as f:
                        f.write(json.dumps(frame, ensure_ascii=False) + "\\n")
                    if frame.get("type") == "hello":
                        sys.stdout.write(json.dumps({
                            "type": "ready", "protocol_version": 1,
                            "exec_version": "rec", "capabilities": {},
                        }) + "\\n")
                    elif frame.get("type") == "chat":
                        sys.stdout.write(json.dumps({
                            "type": "chat_done",
                            "request_id": frame.get("request_id", ""),
                            "text": "ok", "executed": False,
                        }) + "\\n")
                    sys.stdout.flush()
                '''
            ),
            encoding="utf-8",
        )
        frames_path = mock_brain_script.parent / "frames.jsonl"

        transport = StdioTransport(
            (sys.executable, str(script), str(frames_path)),
            timeout_seconds=5.0,
            handshake_timeout_seconds=5.0,
        )
        async with transport as t:
            await t.request("/v1/chat", {"session_id": "s1", "text": "原话"})

        for line in frames_path.read_text(encoding="utf-8").splitlines():
            seen.append(json.loads(line))

        chat = [f for f in seen if f.get("type") == "chat"]
        assert len(chat) == 1, f"应恰好发一帧 chat，实际帧序列: {seen}"
        frame = chat[0]
        assert "request_id" in frame and frame["request_id"]
        assert frame["session_id"] == "s1"
        assert frame["text"] == "原话"
        # 关键否定断言：不能出现 Task 帧的字段。
        assert "objective" not in frame, "chat 帧不该有 objective（那是 task 的字段）"
        assert "annotation" not in frame, "chat 帧不该有 annotation"
        assert "constraints" not in frame
        assert "deadline_seconds" not in frame
        assert not any(f.get("type") == "task" for f in seen), "不能发 task 帧"

    async def test_chat_done_error_raises_server_error(
        self, mock_brain_script: Path
    ) -> None:
        """``chat_done.error`` 有值 = 这一轮失败，抛异常但连接仍可用。"""
        transport = stdio_for(mock_brain_script, mode="fail")
        async with transport as t:
            with pytest.raises(BrainServerError) as exc:
                await t.request("/v1/chat", {"session_id": "s", "text": "t"})
            assert "工具炸了" in str(exc.value)

            # 同一个连接上再问一次仍然能走通（替身按模式回同样内容，
            # 所以还是失败 —— 关键是「没挂死」而不是「这次成功」）。
            with pytest.raises(BrainServerError):
                await t.request("/v1/chat", {"session_id": "s", "text": "t"})

    async def test_chat_result_parses_extra_trace_key(self) -> None:
        """``chat_done`` 多一个 ``trace`` 键时，``ChatResult`` 不能炸。

        契约：``ChatResult`` 只取它认识的字段，多余键一律忽略。
        这条防止「大脑加了个字段，适配器全挂」这类向后兼容事故。
        """
        payload = {
            "reply": "干完了",
            "executed": True,
            "task_id": "t-9",
            "elapsed_ms": 123,
            "trace": "stages=2 elapsed_ms=100 cancelled=False",
            "unknown_future_field": {"nested": 1},
        }
        r = ChatResult.from_payload(payload)
        assert (r.reply, r.executed, r.task_id, r.elapsed_ms) == (
            "干完了",
            True,
            "t-9",
            123,
        )
        # trace 要能透出来（它是一行摘要，用于排查「到底跑没跑」）。
        assert r.trace == "stages=2 elapsed_ms=100 cancelled=False"

    async def test_chat_result_trace_absent_is_none(self) -> None:
        """没执行的那一轮没有 trace 键 —— 不能变成空串（会误导成「有但丢了」）。"""
        r = ChatResult.from_payload({"reply": "好的", "executed": False})
        assert r.trace is None

    async def test_health_is_local_assertion(self, mock_brain_script: Path) -> None:
        """``/v1/health`` 不发帧就答 —— 探活不该变成一次可超时的网络操作。"""
        transport = stdio_for(mock_brain_script)
        # 连 connect 都不调：stdio 的 health 是纯本地断言。
        data = await transport.request("/v1/health", {})

        assert data["ok"] is True
        assert data["model"] == "stdio"
        assert transport._proc is None, "health 不该起子进程"

    async def test_delete_maps_to_cancel_frame(self, mock_brain_script: Path) -> None:
        transport = stdio_for(mock_brain_script)
        async with transport as t:
            data = await t.request("/v1/session/qq:1", {}, method="DELETE")

        assert data["ok"] is True
        # 协议里没有「清掉几轮」的回报，编一个数字等于撒谎。
        assert data["cleared"] == 0
        assert data["completed_stages"] == ["run"]

    async def test_unknown_path_rejected(self, mock_brain_script: Path) -> None:
        transport = stdio_for(mock_brain_script)
        with pytest.raises(BrainBadRequest) as exc:
            await transport.request("/v1/nope", {})
        assert "/v1/chat" in str(exc.value)

    async def test_rejected_task_raises_bad_request(
        self, mock_brain_script: Path
    ) -> None:
        """对端回 4xxx error 帧必须变成明确异常，而不是等超时。"""
        transport = stdio_for(mock_brain_script, mode="reject")
        async with transport as t:
            with pytest.raises(BrainBadRequest) as exc:
                await t.request("/v1/chat", {"session_id": "s", "text": "t"})
        assert "会话已满" in str(exc.value)

    async def test_failed_chat_done_raises_server_error(
        self, mock_brain_script: Path
    ) -> None:
        transport = stdio_for(mock_brain_script, mode="fail")
        async with transport as t:
            with pytest.raises(BrainServerError) as exc:
                await t.request("/v1/chat", {"session_id": "s", "text": "t"})
        assert "工具炸了" in str(exc.value)


# --------------------------------------------------------------------------- #
# 5./6. StdioTransport：起不来 / 死了
# --------------------------------------------------------------------------- #


class TestStdioFailure:
    async def test_missing_executable_message_is_clear(self) -> None:
        """找不到可执行文件：错误里要有具体命令名，而不是光秃秃的 FileNotFoundError。"""
        transport = StdioTransport(("/nonexistent/jarvis-binary-xyz", "brain"))
        with pytest.raises(BrainUnavailable) as exc:
            await transport.connect()

        message = str(exc.value)
        assert "jarvis-binary-xyz" in message
        assert "PATH" in message

    async def test_handshake_timeout(self, mock_brain_script: Path) -> None:
        """子进程不回 ready → 握手超时，且不挂死。"""
        transport = stdio_for(
            mock_brain_script, mode="silent", handshake_timeout_seconds=0.3
        )
        with pytest.raises(BrainUnavailable) as exc:
            await transport.connect()
        assert "ready" in str(exc.value)

    async def test_process_exit_fails_pending_request(
        self, mock_brain_script: Path
    ) -> None:
        """子进程握手后立刻退出：request 必须报错，不能挂在 future 上。"""
        transport = stdio_for(mock_brain_script, mode="exit_after_ready")
        async with transport as t:
            with pytest.raises(BrainUnavailable) as exc:
                await asyncio.wait_for(
                    t.request("/v1/chat", {"session_id": "s", "text": "t"}),
                    timeout=5.0,
                )
        assert "退出" in str(exc.value)

    async def test_close_is_idempotent(self, mock_brain_script: Path) -> None:
        transport = stdio_for(mock_brain_script)
        await transport.connect()
        await transport.close()
        await transport.close()  # 第二次不炸

    async def test_reconnect_after_close(self, mock_brain_script: Path) -> None:
        """关掉后还能再连 —— 与 HTTP 传输「aclose 后仍可用」对齐。"""
        transport = stdio_for(mock_brain_script)
        async with transport as t:
            first = await t.request("/v1/chat", {"session_id": "s", "text": "一"})
        async with transport as t:
            second = await t.request("/v1/chat", {"session_id": "s", "text": "二"})

        assert first["reply"] == "收到: 一"
        assert second["reply"] == "收到: 二"

    async def test_voice_endpoints_report_no_channel(
        self, mock_brain_script: Path
    ) -> None:
        """stdio 没有音频通道：报错要说清是哪条传输、哪个端点，而不是空异常。"""
        transport = stdio_for(mock_brain_script)
        with pytest.raises(BrainBadRequest) as exc:
            await transport.transcribe(b"RIFFxx", "a.wav")
        assert "stdio" in str(exc.value)
        assert "/v1/audio/transcriptions" in str(exc.value)

    async def test_empty_command_rejected(self) -> None:
        with pytest.raises(ValueError):
            StdioTransport(())


# --------------------------------------------------------------------------- #
# 7./8. 注册表
# --------------------------------------------------------------------------- #


class TestTransportRegistry:
    def test_builds_known_transports(self) -> None:
        registry = TransportRegistry()
        http = registry.create("http", base_url="http://127.0.0.1:8787")
        stdio = registry.create("stdio", command=("jarvis", "brain"))

        assert isinstance(http, HttpTransport)
        assert isinstance(stdio, StdioTransport)
        # 名字大小写不敏感：环境变量里常写大写
        assert isinstance(registry.create("HTTP", base_url="http://x:1"), HttpTransport)

    def test_available_lists_both(self) -> None:
        assert set(TransportRegistry().available()) == {"http", "stdio"}

    def test_unknown_transport_lists_options(self) -> None:
        """未知传输的报错必须列出可选项 —— 只说「不支持」等于让人猜拼写。"""
        with pytest.raises(ValueError) as exc:
            TransportRegistry().create("websocket")

        message = str(exc.value)
        assert "websocket" in message
        assert "http" in message
        assert "stdio" in message

    def test_register_duplicate_rejected(self) -> None:
        registry = TransportRegistry()
        with pytest.raises(ValueError):
            registry.register("http", HttpTransport)
        # 显式覆盖才允许
        registry.register("http", HttpTransport, replace=True)

    def test_build_transport_from_connection(self) -> None:
        cfg = JarvisConfig(transport="http", base_url="http://127.0.0.1:9000")
        transport = build_transport(cfg.connection())
        assert isinstance(transport, HttpTransport)
        assert transport.base_url == "http://127.0.0.1:9000"

    def test_build_transport_stdio_keeps_command(self) -> None:
        cfg = JarvisConfig(
            transport="stdio",
            command=("jarvis", "brain", "--exec-cmd", "jarvis exec --cwd ."),
        )
        transport = build_transport(cfg.connection())
        assert isinstance(transport, StdioTransport)


# --------------------------------------------------------------------------- #
# 9./10./11. BrainClient 的两种构造
# --------------------------------------------------------------------------- #


class TestBrainClientConstruction:
    async def test_base_url_still_works(self, mock_Jarvis: MockJarvis) -> None:
        """向后兼容：老写法一行不改，内部自己建 HttpTransport。"""
        mock_Jarvis.on("/v1/chat", (200, {"reply": "legacy"}))
        client = BrainClient(mock_Jarvis.base_url, max_retries=0, retry_backoff=(0.0,))
        try:
            result = await client.chat("s", "t", "u", "p")
        finally:
            await client.aclose()

        assert result.reply == "legacy"
        assert isinstance(client.transport, HttpTransport)

    async def test_explicit_transport(self, mock_brain_script: Path) -> None:
        transport = stdio_for(mock_brain_script)
        client = BrainClient(transport=transport)
        try:
            result = await client.chat("s", "你好", "u", "p")
        finally:
            await client.aclose()

        assert result.reply == "收到: 你好"

    def test_neither_given_raises(self) -> None:
        with pytest.raises(ValueError) as exc:
            BrainClient()
        assert "base_url" in str(exc.value) and "transport" in str(exc.value)

    def test_transport_takes_precedence(self, mock_brain_script: Path) -> None:
        """两个都给时以 transport 为准，但别静默 —— 至少不能报错。"""
        transport = stdio_for(mock_brain_script)
        client = BrainClient("http://127.0.0.1:1", transport=transport)
        assert client.transport is transport

    async def test_custom_transport_is_used(self) -> None:
        """自定义传输（不继承任何具体类）也要能塞进 BrainClient。"""

        class FakeTransport(BrainTransport):
            name = "fake"

            def __init__(self) -> None:
                self.calls: list[tuple[str, dict]] = []

            async def connect(self) -> None:
                pass

            async def request(self, path: str, payload: dict, *, method: str = "POST"):
                self.calls.append((path, payload))
                return {"reply": "fake", "cleared": 3}

            async def close(self) -> None:
                pass

        fake = FakeTransport()
        client = BrainClient(transport=fake)
        assert (await client.chat("s", "t", "u", "p")).reply == "fake"
        assert await client.clear_session("s") == 3
        assert [c[0] for c in fake.calls] == ["/v1/chat", "/v1/session/s"]

    async def test_protocol_error_from_transport_propagates(self) -> None:
        """传输回了个没有 reply 的对象：BrainClient 侧仍要判成协议错误。"""

        class EmptyTransport(BrainTransport):
            name = "empty"

            async def connect(self) -> None:
                pass

            async def request(self, path: str, payload: dict, *, method: str = "POST"):
                return {"executed": False}

            async def close(self) -> None:
                pass

        client = BrainClient(transport=EmptyTransport())
        with pytest.raises(BrainProtocolError):
            await client.chat("s", "t", "u", "p")


# --------------------------------------------------------------------------- #
# 12./13. 配置
# --------------------------------------------------------------------------- #


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


class TestConfigTransport:
    def test_stdio_with_command_list(self, tmp_path: Path) -> None:
        cfg = load_config(
            _write(
                tmp_path,
                '[core.jarvis]\n'
                'transport = "stdio"\n'
                'command = ["jarvis", "brain", "--exec-cmd", "jarvis exec --cwd ."]\n',
            ),
            env={},
        )

        jarvis = cfg.core.jarvis
        assert jarvis.transport == "stdio"
        # 数组元素里的空格属于**同一个**参数，不能被切开
        assert jarvis.command == (
            "jarvis",
            "brain",
            "--exec-cmd",
            "jarvis exec --cwd .",
        )
        assert jarvis.connection().command == jarvis.command

    def test_default_transport_is_http(self, tmp_path: Path) -> None:
        """没写 transport 时缺省 http（向后兼容）。"""
        cfg = load_config(
            _write(tmp_path, '[core.jarvis]\nbase_url = "http://10.0.0.9:8787"\n'),
            env={},
        )
        assert cfg.core.jarvis.transport == "http"
        assert cfg.core.jarvis.base_url == "http://10.0.0.9:8787"
        assert cfg.core.jarvis.command == ()

    def test_stdio_without_command_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError) as exc:
            load_config(_write(tmp_path, '[core.jarvis]\ntransport = "stdio"\n'), env={})
        assert "command" in str(exc.value)

    def test_unknown_transport_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError) as exc:
            load_config(_write(tmp_path, '[core.jarvis]\ntransport = "carrier-pigeon"\n'), env={})
        message = str(exc.value)
        assert "carrier-pigeon" in message
        assert "http" in message and "stdio" in message

    def test_command_from_env_is_shlex_split(self) -> None:
        """环境变量只能给字符串；引号里的空格不能被切开。"""
        cfg = load_config(
            None,
            env={
                "jarvis_adapter__CORE__JARVIS__TRANSPORT": "stdio",
                "jarvis_adapter__CORE__JARVIS__COMMAND": (
                    'jarvis brain --exec-cmd "jarvis exec --cwd ."'
                ),
            },
        )
        assert cfg.core.jarvis.command == (
            "jarvis",
            "brain",
            "--exec-cmd",
            "jarvis exec --cwd .",
        )

    def test_stdio_needs_no_base_url(self) -> None:
        """stdio 场景下 base_url 为空是合法状态。"""
        cfg = JarvisConfig(transport="stdio", base_url="", command=("jarvis", "brain"))
        assert cfg.base_url == ""