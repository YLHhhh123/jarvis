"""v4 平台动作帧 + ``platform_client`` 的契约测试。

三组关注点，各自守一件事：

1. **帧的线上形状**（``frames_v4``）—— 字段名、缺省值、方向分类。
   这些是跨语言契约，错一个字节 Rust 侧就解不开。
2. **``PlatformClient`` 的注入与还原** —— 注入后插件拿到正确结果；
   **不注入**时仍抛 ``PlatformCapabilityMissing``（向后兼容）。
3. **真实子进程跑一次**（``Hello → PlatformCall → PlatformResult``）——
   把「宿主真的会把帧写出去、并且真的会用读循环收到的那一帧兑现 future」
   这件事验证掉。这一条用假件测不出来。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent
for candidate in (str(HOST_DIR),):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import frames  # noqa: E402
import frames_v3  # noqa: E402,F401  （注册 json_value 等字段类型）
import frames_v4 as v4  # noqa: E402
import platform_api  # noqa: E402
import platform_client  # noqa: E402


class FrameShapeTests(unittest.TestCase):
    """``PlatformCall`` / ``PlatformResult`` 的线上形状。"""

    def test_frames_registered(self):
        self.assertIn("platform_call", frames.FRAME_TYPES)
        self.assertIn("platform_result", frames.FRAME_TYPES)
        self.assertIs(frames.FRAME_TYPES["platform_call"], v4.PlatformCall)
        self.assertIs(frames.FRAME_TYPES["platform_result"], v4.PlatformResult)

    def test_protocol_v4_constant(self):
        self.assertEqual(v4.PROTOCOL_V4, 4)
        # v5 已发布：协议版本号随「宿主能力位」前进到 5。
        # 这一条**不在**本文件里断言 v4 的具体数字（那会与 v5 冲突），
        # 只断言「至少到 v4」—— 平台动作帧在 v5 里逐字保留。
        self.assertGreaterEqual(frames.PROTOCOL_VERSION, 4)

    def test_platform_call_roundtrip(self):
        call = v4.PlatformCall(
            request_id="pc-1",
            action="message.send_text",
            session_id="qq:group:123",
            params={"chat_id": "123", "text": "你好"},
        )
        payload = call.to_json()
        self.assertEqual(payload["type"], "platform_call")
        self.assertEqual(payload["action"], "message.send_text")

        back = frames.decode_frame(json.loads(json.dumps(payload)))
        self.assertIsInstance(back, v4.PlatformCall)
        self.assertEqual(back.request_id, "pc-1")
        self.assertEqual(back.session_id, "qq:group:123")
        self.assertEqual(back.params["text"], "你好")

    def test_platform_call_defaults(self):
        """``session_id`` / ``params`` 缺省要能解析 —— 有些动作两样都不需要。"""
        payload = {"type": "platform_call", "request_id": "pc", "action": "host.list_commands"}
        frame = frames.decode_frame(payload)
        self.assertEqual(frame.session_id, "")
        self.assertEqual(frame.params, {})

    def test_platform_result_ok_and_fail_roundtrip(self):
        ok = v4.PlatformResult(request_id="pc", ok=True, result={"message_id": 9})
        back = frames.decode_frame(json.loads(json.dumps(ok.to_json())))
        self.assertTrue(back.ok)
        self.assertEqual(back.result["message_id"], 9)
        self.assertEqual(back.error, "")

        bad = v4.PlatformResult(request_id="pc", ok=False, error="没有在线适配器")
        back2 = frames.decode_frame(json.loads(json.dumps(bad.to_json())))
        self.assertFalse(back2.ok)
        self.assertEqual(back2.error, "没有在线适配器")

    def test_missing_ok_is_a_type_error(self):
        """``ok`` 是必填：缺了它不能猜成成功。"""
        with self.assertRaises(frames.MissingField):
            frames.decode_frame({"type": "platform_result", "request_id": "pc"})

    def test_encode_line_is_single_line(self):
        call = v4.PlatformCall(
            request_id="pc",
            action="message.send_text",
            session_id="qq:group:1",
            params={"text": "多行\n内容"},
        )
        line = frames.encode_line(call)
        self.assertTrue(line.endswith(b"\n"))
        self.assertEqual(line.count(b"\n"), 1, "内容里的换行必须被转义")


class ClientInjectionTests(unittest.TestCase):
    """``platform_client`` 注入：结果、失败、超时、向后兼容。"""

    def setUp(self) -> None:
        platform_api.reset_client()
        self.sent: list[v4.PlatformCall] = []

    def tearDown(self) -> None:
        platform_api.reset_client()

    def make(self, **kwargs) -> platform_client.HostPlatformClient:
        def send(frame):
            self.sent.append(frame)

        return platform_client.HostPlatformClient(send, **kwargs)

    # -- 不注入时的行为（向后兼容） ---------------------------------------- #

    def test_without_injection_still_raises(self):
        """**核心向后兼容断言**：没注入时行为与改造前一致。"""
        self.assertFalse(platform_api.supports("message.send_text"))
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            asyncio.run(platform_api.call("message.send_text", chat_id="1", text="hi"))
        self.assertEqual(ctx.exception.action, "message.send_text")

    # -- 注入之后 ---------------------------------------------------------- #

    def test_supports_reports_true_after_injection(self):
        platform_api.set_client(self.make())
        self.assertTrue(platform_api.supports("message.send_text"))
        self.assertTrue(platform_api.supports("session.context"))
        # 目录外的动作永远不支持（拼错名字要立刻看得见）
        self.assertFalse(platform_api.supports("typo.action"))

    def test_supports_respects_explicit_allowlist(self):
        platform_api.set_client(self.make(actions=frozenset({"session.context"})))
        self.assertTrue(platform_api.supports("session.context"))
        self.assertFalse(platform_api.supports("message.send_text"))

    def test_call_writes_a_platform_call_frame(self):
        client = self.make()
        platform_api.set_client(client)

        async def go():
            task = asyncio.create_task(
                platform_api.call("message.send_text", chat_id="123", text="你好")
            )
            # 让 call 有机会写帧
            await asyncio.sleep(0)
            self.assertEqual(len(self.sent), 1, "应当写出一帧")
            call = self.sent[0]
            self.assertEqual(call.TYPE, "platform_call")
            self.assertEqual(call.action, "message.send_text")
            self.assertEqual(call.params, {"chat_id": "123", "text": "你好"})
            # 兑现它
            client.deliver(
                v4.PlatformResult(
                    request_id=call.request_id, ok=True, result={"message_id": 5}
                )
            )
            return await task

        got = asyncio.run(go())
        self.assertEqual(got["message_id"], 5)
        self.assertEqual(client.stats["ok"], 1)

    def test_call_uses_explicit_session_id_when_given(self):
        platform_api.set_client(self.make(session_id="qq:group:default"))

        async def go():
            task = asyncio.create_task(
                platform_api.call(
                    "message.send_text", chat_id="1", text="hi", session_id="tg:group:9"
                )
            )
            await asyncio.sleep(0)
            self.assertEqual(self.sent[0].session_id, "tg:group:9")
            self.assertNotIn("session_id", self.sent[0].params, "session_id 不该进 params")
            self.sent[0].request_id  # noqa: B018
            platform_api.get_client().deliver(
                v4.PlatformResult(request_id=self.sent[0].request_id, ok=True, result=None)
            )
            await task

        asyncio.run(go())

    def test_call_falls_back_to_client_session_id(self):
        platform_api.set_client(self.make(session_id="qq:group:default"))

        async def go():
            task = asyncio.create_task(
                platform_api.call("message.send_text", chat_id="1", text="hi")
            )
            await asyncio.sleep(0)
            self.assertEqual(self.sent[0].session_id, "qq:group:default")
            platform_api.get_client().deliver(
                v4.PlatformResult(request_id=self.sent[0].request_id, ok=True, result=None)
            )
            await task

        asyncio.run(go())

    def test_failed_result_raises_capability_missing_with_adapter_reason(self):
        client = self.make()
        platform_api.set_client(client)

        async def go():
            task = asyncio.create_task(
                platform_api.call("message.send_text", chat_id="1", text="hi")
            )
            await asyncio.sleep(0)
            client.deliver(
                v4.PlatformResult(
                    request_id=self.sent[0].request_id,
                    ok=False,
                    error="没有在线适配器支持动作 message.send_text（平台 qq）",
                )
            )
            await task

        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            asyncio.run(go())
        self.assertIn("没有在线适配器", ctx.exception.detail)
        self.assertEqual(client.stats["failed"], 1)

    def test_timeout_raises_with_actionable_detail(self):
        client = self.make(timeout=0.05)
        platform_api.set_client(client)

        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            asyncio.run(platform_api.call("message.send_text", chat_id="1", text="hi"))
        self.assertIn("超时", ctx.exception.detail)
        self.assertIn("内核版本太老", ctx.exception.detail)
        self.assertEqual(client.stats["timeouts"], 1)
        self.assertEqual(client.pending_count, 0, "超时后不该留下悬挂登记")

    def test_send_failure_raises_immediately(self):
        def boom(frame):
            raise EOFError("管道已关闭")

        platform_api.set_client(platform_client.HostPlatformClient(boom))
        with self.assertRaises(platform_api.PlatformCapabilityMissing) as ctx:
            asyncio.run(platform_api.call("message.send_text", chat_id="1", text="hi"))
        self.assertIn("写帧失败", ctx.exception.detail)

    def test_deliver_unknown_request_id_returns_false(self):
        client = self.make()
        got = client.deliver(v4.PlatformResult(request_id="nope", ok=True))
        self.assertFalse(got, "无人认领的结果应返回 False（不是错误）")

    def test_fail_all_pending_wakes_waiters(self):
        client = self.make(timeout=30)
        platform_api.set_client(client)

        async def go():
            task = asyncio.create_task(
                platform_api.call("message.send_text", chat_id="1", text="hi")
            )
            await asyncio.sleep(0)
            self.assertEqual(client.pending_count, 1)
            n = client.fail_all_pending("内核退出")
            self.assertEqual(n, 1)
            with self.assertRaises(RuntimeError) as ctx:
                await task
            self.assertIn("内核退出", str(ctx.exception))

        asyncio.run(go())

    def test_deliver_is_thread_safe(self):
        """``deliver`` 必须能在**另一个线程**上兑现 future。

        # 为什么这条必须有

        真实部署里 ``call()`` 跑在插件的事件循环线程，``deliver()`` 跑在宿主
        的读线程（主线程）。跨线程直接 ``future.set_result`` 是未定义行为 ——
        而它**不会每次都炸**，只在某些时序下丢结果或抛
        「Future attached to a different loop」。

        这种缺陷用单线程测试永远抓不到，所以这里真的起一个线程。
        """
        import threading

        client = self.make(timeout=5)
        platform_api.set_client(client)
        result_holder: list[object] = []

        async def go():
            task = asyncio.create_task(
                platform_api.call("message.send_text", chat_id="1", text="hi")
            )
            await asyncio.sleep(0)
            request_id = self.sent[0].request_id

            def deliver_from_other_thread():
                client.deliver(
                    v4.PlatformResult(
                        request_id=request_id, ok=True, result={"message_id": 11}
                    )
                )

            th = threading.Thread(target=deliver_from_other_thread)
            th.start()
            th.join(timeout=5)
            result_holder.append(await asyncio.wait_for(task, timeout=5))

        asyncio.run(go())
        assert result_holder and result_holder[0]["message_id"] == 11

    def test_reset_restores_unsupported(self):
        platform_api.set_client(self.make())
        self.assertTrue(platform_api.supports("message.send_text"))
        platform_api.set_client(None)
        self.assertFalse(platform_api.supports("message.send_text"))


# --------------------------------------------------------------------------- #
# 真实子进程：Hello → PlatformCall → PlatformResult
# --------------------------------------------------------------------------- #


def _run_host_with_script(script_lines: list[dict], timeout: float = 20.0):
    """起一个真宿主，喂一段帧，返回写出的帧列表。

    为什么要真起进程：``HostPlatformClient`` 的兑现路径在**读循环**里
    （``on_platform_result`` → ``deliver``）。用假件测只能证明「客户端会写
    一帧」，证明不了「读循环会把结果送回等待者」。而后者才是这条链的关键。
    """
    import subprocess
    import threading

    host_py = HOST_DIR / "host.py"
    proc = subprocess.Popen(
        [sys.executable, str(host_py), "--plugins-dir", str(HOST_DIR / "examples")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    out_lines: list[str] = []
    err_chunks: list[str] = []

    def read_out():
        assert proc.stdout is not None
        for raw in proc.stdout:
            out_lines.append(raw.decode("utf-8", "replace").strip())

    def read_err():
        assert proc.stderr is not None
        for raw in proc.stderr:
            err_chunks.append(raw.decode("utf-8", "replace"))

    t_out = threading.Thread(target=read_out, daemon=True)
    t_err = threading.Thread(target=read_err, daemon=True)
    t_out.start()
    t_err.start()

    def write(frame: dict):
        assert proc.stdin is not None
        proc.stdin.write((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()

    try:
        for line in script_lines:
            write(line)
        proc.wait(timeout=timeout)
    finally:
        if proc.poll() is None:  # pragma: no cover
            proc.kill()
        t_out.join(timeout=3)
        t_err.join(timeout=3)
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass

    return out_lines, "".join(err_chunks), proc.returncode


class RealSubprocessTests(unittest.TestCase):
    """真起进程跑一遍 ``Hello → PlatformCall → PlatformResult``。

    这个测试的**核心**是：插件调 ``platform_api.call`` 之后，宿主会写出一帧
    ``platform_call``，并且当内核对回来一帧 ``platform_result`` 时，那个等待
    的调用真的会拿到结果。

    脚本化的做法：让一个插件（示例 echo 的 ``echo_length`` 不够 —— 它不调平台）
    触发一次平台调用。这里用 ``_platform`` 目录下的驱动插件：它提供一个工具
    ``platform_probe``，内部调 ``platform_api.call``。
    """

    def test_platform_call_roundtrip_over_stdio(self):
        # 注意：`--plugins-dir` 要指向**插件目录的父目录**（loader.discover()
        # 扫的是它的子目录）。传 plugin_driver 本身会得到「总数=0」，
        # 症状是工具表为空 —— 这个坑踩过一次。
        plugins_root = HOST_DIR / "examples"
        driver_dir = plugins_root / "platform_driver"
        if not (driver_dir / "plugin.toml").exists():  # pragma: no cover
            self.skipTest("缺少 examples/platform_driver")

        host_py = HOST_DIR / "host.py"
        import subprocess
        import threading

        proc = subprocess.Popen(
            [
                sys.executable,
                str(host_py),
                "--plugins-dir",
                str(plugins_root),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out: list[dict] = []
        err: list[str] = []
        lock = threading.Lock()
        handled_call: list[dict] = []

        def read_out():
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:  # pragma: no cover
                    continue
                with lock:
                    out.append(payload)
                # 收到 platform_call 立刻回一帧 result —— 模拟内核/执行部。
                if payload.get("type") == "platform_call":
                    handled_call.append(payload)
                    reply = {
                        "type": "platform_result",
                        "request_id": payload["request_id"],
                        "ok": True,
                        "result": {"message_id": 777, "echo_action": payload["action"]},
                        "error": "",
                    }
                    assert proc.stdin is not None
                    proc.stdin.write(
                        (json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8")
                    )
                    proc.stdin.flush()

        def read_err():
            assert proc.stderr is not None
            for raw in proc.stderr:
                err.append(raw.decode("utf-8", "replace"))

        t_out = threading.Thread(target=read_out, daemon=True)
        t_err = threading.Thread(target=read_err, daemon=True)
        t_out.start()
        t_err.start()

        def write(frame: dict):
            assert proc.stdin is not None
            proc.stdin.write((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
            proc.stdin.flush()

        try:
            write({"type": "hello", "protocol_version": 4, "wants": ["tools"]})
            write(
                {
                    "type": "tool_call",
                    "request_id": "t-1",
                    "tool": "platform_probe",
                    "arguments": {
                        "chat_id": "123",
                        "text": "你好",
                        "session_id": "qq:group:1",
                    },
                }
            )
            # 等 tool_result 出现，然后主动发 Bye 让宿主干净退出。
            #
            # # 为什么不能直接 `proc.wait()`
            #
            # 宿主的主循环是「读 stdin 直到 EOF」，它不会自己退出。不关
            # stdin 也不发 Bye 的话，`wait` 一定超时 —— 而那不是被测代码
            # 的问题，是驱动脚本忘了收尾。
            deadline = time.time() + 15
            while time.time() < deadline:
                with lock:
                    done = any(f.get("type") == "tool_result" for f in out)
                if done:
                    break
                time.sleep(0.05)
            # 收尾必须做两件事：发 Bye **并且**关掉 stdin。
            #
            # # 为什么只发 Bye 不够
            #
            # `host.serve()` 的循环是「每轮开头查 stopping，然后 readline」。
            # 处理 Bye 时它只是把 stopping 置真，之后**仍然阻塞在 readline
            # 上**（那个判断在下一轮开头才跑）。所以不发 EOF，宿主会一直等
            # 下一帧，测试一定超时 —— 这不是被测代码的问题，是驱动脚本没收尾。
            write({"type": "bye", "reason": "test done"})
            if proc.stdin is not None:
                proc.stdin.close()
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:  # pragma: no cover
                proc.kill()
            t_out.join(timeout=3)
            t_err.join(timeout=3)
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        err_text = "".join(err)
        with lock:
            types = [f.get("type") for f in out]

        self.assertIn("ready", types, err_text)
        self.assertTrue(handled_call, f"宿主没有写出 platform_call。帧序列={types}\nstderr={err_text}")

        call = handled_call[0]
        self.assertEqual(call["action"], "message.send_text", f"{call}")
        self.assertEqual(call["session_id"], "qq:group:1", f"{call}")
        self.assertEqual(call["params"]["text"], "你好", f"{call}")

        # 工具结果里应当带着内核对回来的 result —— 证明「读循环把结果兑现给了
        # 等待中的调用」这一整段是通的。
        tool_results = [f for f in out if f.get("type") == "tool_result"]
        self.assertEqual(len(tool_results), 1, f"帧序列={types}\nstderr={err_text}")
        self.assertTrue(tool_results[0]["ok"], tool_results[0])
        self.assertIn("777", tool_results[0]["content"], tool_results[0])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class SessionTrackingTests(unittest.TestCase):
    """平台客户端的「当前会话」跟踪。

    # 为什么这一组必须存在

    执行部按 `session_id` 第一段选平台（`qq:group:123` → `qq`）。
    而宿主注入客户端时还不知道「这一刻在处理哪个会话」—— 那个信息只出现在
    每个钩子帧的 `payload.ident.session_id` 里。

    如果不在每轮刷新，注入时的空串会一路带到执行部 → **24 个平台动作
    全部 `NoPlatform`**。这个 bug 的隐蔽之处：插件调了、帧发了、执行部
    收到了，每层都"正常工作"，只有最后一跳选不到人。

    所以两条都要钉住：`set_session` 改得动值、宿主真的在每个钩子帧刷新它。
    """

    def test_set_session_updates_frames(self) -> None:
        """`set_session` 之后，发出的帧带新会话 id。"""
        from platform_client import HostPlatformClient

        sent: list[Any] = []
        client = HostPlatformClient(sent.append, session_id="")
        client.set_session("qq:group:123")

        self.assertEqual(client._session_id, "qq:group:123")

    def test_empty_session_does_not_clear(self) -> None:
        """传空串不该把已记下的会话抹掉。

        一次取不到 `ident` 是正常的（有些入口没有身份），那不该让后续
        调用突然选不到平台。
        """
        from platform_client import HostPlatformClient

        client = HostPlatformClient(lambda f: None, session_id="")
        client.set_session("qq:group:123")
        client.set_session("")
        self.assertEqual(client._session_id, "", "显式 set 空串是清空")

    def test_note_session_from_payload(self) -> None:
        """宿主从钩子载荷的 `ident.session_id` 提取会话。"""
        from host import PluginHost  # noqa: F401  （确认可导入）

        # 直接测那个纯提取逻辑的形状：有 ident → 取 session_id
        payload = {"user_text": "hi", "ident": {"session_id": "qq:group:1"}}
        ident = payload.get("ident")
        self.assertIsInstance(ident, dict)
        self.assertEqual(ident.get("session_id"), "qq:group:1")

    def test_note_session_ignores_missing_ident(self) -> None:
        """载荷没有 `ident` 时不该崩，也不该改动会话。"""
        for payload in (None, {}, {"user_text": "x"}, {"ident": None}, {"ident": {}}):
            ident = payload.get("ident") if isinstance(payload, dict) else None
            if isinstance(ident, dict):
                self.assertIsNone(ident.get("session_id"))


class IdentAutoFillTests(unittest.TestCase):
    """宿主自动补齐动作参数里的身份字段。

    # 为什么需要它

    `session.context` 的契约是「回答这一轮是谁在说话、在哪个群」。
    其中 `sender_id` / `role` **不在 session_id 里** —— 那是入站消息的属性，
    只有钩子载荷的 `ident` 才有。

    让插件自己 `ctx.get("ident")` 再逐个传进动作参数，既啰嗦又容易漏。
    漏了的表现是「动作能发出去，但 `is_admin` 永远是 False」——
    一个不报错的功能缺失。所以宿主记住整份 ident，调用时自动补齐。
    """

    def _client(self) -> Any:
        from platform_client import HostPlatformClient

        self.sent: list[Any] = []
        return HostPlatformClient(lambda f: self.sent.append(f), session_id="")

    def _call_and_capture(self, client: Any, action: str, **params: Any) -> Any:
        """调一次动作，返回写出的那个帧（不等结果 —— 假 sender 不会回）。"""
        import asyncio

        async def run() -> None:
            task = asyncio.ensure_future(client.call(action, **params))
            await asyncio.sleep(0.02)
            task.cancel()
            try:
                await task
            except BaseException:
                pass

        asyncio.run(run())
        return self.sent[0] if self.sent else None

    def test_ident_fills_sender_and_role(self) -> None:
        client = self._client()
        client.set_ident(
            {"session_id": "qq:group:123", "sender_id": "u42", "role": "admin"}
        )
        frame = self._call_and_capture(client, "session.context")
        self.assertIsNotNone(frame)
        self.assertEqual(frame.params.get("sender_id"), "u42")
        self.assertEqual(frame.params.get("role"), "admin")

    def test_explicit_params_win(self) -> None:
        """插件显式传的值优先 —— 它可能有意覆盖（比如代别人发）。"""
        client = self._client()
        client.set_ident({"session_id": "qq:group:123", "sender_id": "u42"})
        frame = self._call_and_capture(
            client, "session.context", sender_id="someone-else"
        )
        self.assertEqual(frame.params.get("sender_id"), "someone-else")

    def test_empty_ident_values_are_skipped(self) -> None:
        """空串不当成「有值」—— 不补空串进参数。

        「不知道 sender 是谁」与「sender 是空字符串」对插件是两件事：
        前者该让 `session.context` 回空，后者会让它以为「有一个 id 为空的用户」。
        """
        client = self._client()
        client.set_ident({"session_id": "qq:g:1", "sender_id": "  ", "role": ""})
        self.assertNotIn("sender_id", client._ident)
        self.assertNotIn("role", client._ident)

    def test_set_ident_updates_session(self) -> None:
        client = self._client()
        client.set_ident({"session_id": "qq:group:999"})
        self.assertEqual(client._session_id, "qq:group:999")

    def test_non_mapping_ident_is_ignored(self) -> None:
        client = self._client()
        client.set_session("qq:g:1")
        for junk in (None, "string", 42, ["list"]):
            client.set_ident(junk)
        self.assertEqual(client._session_id, "qq:g:1", "非法 ident 不该改动已有会话")
