"""v5 宿主能力帧 + ``host_client`` 的契约测试。

四组关注点，各自守一件事：

1. **帧的线上形状**（``frames_v5``）—— 字段名、缺省值、分类。
   这些是跨语言契约，错一个字节 Rust 侧就解不开。
2. **``HostCapabilityClient`` 的注入与还原** —— 注入后插件拿到正确结果；
   **不注入**时仍抛 ``HostCapabilityMissing``（向后兼容）。
3. **四个动作在注入后真能调通**（用假客户端）—— 含失败路径与超时。
4. **真实子进程跑一次**（``Hello → HostCall → HostResult``）——
   把「宿主真的会写帧、并且真的会用读循环收到的那一帧兑现 future」
   这件事验证掉。这一条用假件测不出来。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import frames  # noqa: E402
import frames_v3  # noqa: E402,F401  （注册 json_value 等字段类型）
import frames_v4  # noqa: E402,F401
import frames_v5 as v5  # noqa: E402
import host_api  # noqa: E402
import host_client  # noqa: E402


class FrameShapeTests(unittest.TestCase):
    """``HostCall`` / ``HostResult`` 的线上形状。"""

    def test_frames_registered(self):
        self.assertIn("host_call", frames.FRAME_TYPES)
        self.assertIn("host_result", frames.FRAME_TYPES)
        self.assertIs(frames.FRAME_TYPES["host_call"], v5.HostCall)
        self.assertIs(frames.FRAME_TYPES["host_result"], v5.HostResult)

    def test_protocol_v5_constant(self):
        self.assertEqual(v5.PROTOCOL_V5, 5)
        self.assertEqual(frames.PROTOCOL_VERSION, 5)
        self.assertIn(5, frames.SUPPORTED_PROTOCOL_VERSIONS)

    def test_host_call_roundtrip(self):
        call = v5.HostCall(
            request_id="hc-1",
            action="host.list_commands",
            params={"limit": 10},
        )
        payload = call.to_json()
        self.assertEqual(payload["type"], "host_call")
        self.assertEqual(payload["action"], "host.list_commands")

        back = frames.decode_frame(json.loads(json.dumps(payload)))
        self.assertIsInstance(back, v5.HostCall)
        self.assertEqual(back.request_id, "hc-1")
        self.assertEqual(back.params["limit"], 10)

    def test_host_call_defaults(self):
        """``params`` 缺省要能解析 —— 两个列动作一个参数都不要。"""
        payload = {"type": "host_call", "request_id": "hc", "action": "host.list_personas"}
        frame = frames.decode_frame(payload)
        self.assertEqual(frame.params, {})

    def test_host_result_ok_and_fail_roundtrip(self):
        ok = v5.HostResult(request_id="hc", ok=True, result={"count": 2})
        back = frames.decode_frame(json.loads(json.dumps(ok.to_json())))
        self.assertTrue(back.ok)
        self.assertEqual(back.result["count"], 2)
        self.assertEqual(back.error, "")

        bad = v5.HostResult(request_id="hc", ok=False, error="Jarvis 没有权限分级系统")
        back2 = frames.decode_frame(json.loads(json.dumps(bad.to_json())))
        self.assertFalse(back2.ok)
        self.assertIn("权限分级", back2.error)

    def test_missing_ok_is_a_type_error(self):
        """``ok`` 是必填：缺了它不能猜成成功。"""
        with self.assertRaises(frames.MissingField):
            frames.decode_frame({"type": "host_result", "request_id": "hc"})

    def test_encode_line_is_single_line(self):
        call = v5.HostCall(
            request_id="hc",
            action="host.list_commands",
            params={"note": "多行\n内容"},
        )
        line = frames.encode_line(call)
        self.assertTrue(line.endswith(b"\n"))
        self.assertEqual(line.count(b"\n"), 1, "内容里的换行必须被转义")

    def test_host_result_is_not_platform_result(self):
        """两种应答必须是不同帧类型 —— 失败原因的集合不重叠。"""
        host = v5.HostResult(request_id="x", ok=False, error="内核没有这个概念")
        plat = frames_v4.PlatformResult(request_id="x", ok=False, error="没有在线适配器")
        self.assertNotEqual(host.TYPE, plat.TYPE)
        self.assertNotEqual(host.to_json(), plat.to_json())


class InjectionTests(unittest.TestCase):
    """``host_client`` 注入：结果、失败、超时、向后兼容。"""

    def setUp(self) -> None:
        host_api.reset_client()
        self.sent: list[v5.HostCall] = []

    def tearDown(self) -> None:
        host_api.reset_client()

    def make(self, **kwargs) -> host_client.HostCapabilityClient:
        def send(frame):
            self.sent.append(frame)

        return host_client.HostCapabilityClient(send, **kwargs)

    # -- 不注入时的行为（向后兼容） ---------------------------------------- #

    def test_without_injection_still_raises(self):
        """**核心向后兼容断言**：没注入时行为与改造前一致。"""
        self.assertFalse(host_api.supports("host.list_commands"))
        with self.assertRaises(host_api.HostCapabilityMissing) as ctx:
            asyncio.run(host_api.call("host.list_commands"))
        self.assertEqual(ctx.exception.action, "host.list_commands")
        # 异常里必须说清「缺什么」
        self.assertIn("UnsupportedHostClient", str(ctx.exception), "要指出是默认客户端")

    # -- 注入之后 ---------------------------------------------------------- #

    def test_supports_reports_true_after_injection(self):
        host_api.set_client(self.make())
        for action in (
            "host.list_commands",
            "host.list_personas",
            "media.download",
            "auth.resolve_tier",
        ):
            self.assertTrue(host_api.supports(action), action)
        # 目录外的动作永远不支持（拼错名字要立刻看得见）
        self.assertFalse(host_api.supports("typo.action"))

    def test_supports_respects_explicit_allowlist(self):
        host_api.set_client(self.make(actions=frozenset({"host.list_commands"})))
        self.assertTrue(host_api.supports("host.list_commands"))
        self.assertFalse(host_api.supports("host.list_personas"))

    def test_call_writes_a_host_call_frame(self):
        client = self.make()
        host_api.set_client(client)

        async def go():
            task = asyncio.create_task(host_api.call("host.list_commands"))
            await asyncio.sleep(0)
            self.assertEqual(len(self.sent), 1, "应当写出一帧")
            call = self.sent[0]
            self.assertEqual(call.TYPE, "host_call")
            self.assertEqual(call.action, "host.list_commands")
            client.deliver(
                v5.HostResult(
                    request_id=call.request_id,
                    ok=True,
                    result={"commands": [{"name": "run_command"}], "count": 1},
                )
            )
            return await task

        got = asyncio.run(go())
        self.assertEqual(got["count"], 1)
        self.assertEqual(got["commands"][0]["name"], "run_command")
        self.assertEqual(client.stats["ok"], 1)

    def test_call_passes_params(self):
        client = self.make()
        host_api.set_client(client)

        async def go():
            task = asyncio.create_task(
                host_api.call("auth.resolve_tier", user_id="10086")
            )
            await asyncio.sleep(0)
            self.assertEqual(self.sent[0].params, {"user_id": "10086"})
            client.deliver(
                v5.HostResult(request_id=self.sent[0].request_id, ok=False, error="没有分级")
            )
            with self.assertRaises(host_api.HostCapabilityMissing):
                await task

        asyncio.run(go())

    def test_failed_result_raises_with_kernel_reason(self):
        client = self.make()
        host_api.set_client(client)

        async def go():
            task = asyncio.create_task(
                host_api.call("auth.resolve_tier", user_id="u1")
            )
            await asyncio.sleep(0)
            client.deliver(
                v5.HostResult(
                    request_id=self.sent[0].request_id,
                    ok=False,
                    error="Jarvis 没有权限分级系统，需要先在配置里定义管理员",
                )
            )
            with self.assertRaises(host_api.HostCapabilityMissing) as ctx:
                await task
            return ctx.exception

        exc = asyncio.run(go())
        self.assertIn("没有权限分级系统", exc.detail)
        self.assertEqual(client.stats["failed"], 1)

    def test_timeout_raises_with_actionable_detail(self):
        client = self.make(timeout=0.05)
        host_api.set_client(client)

        with self.assertRaises(host_api.HostCapabilityMissing) as ctx:
            asyncio.run(host_api.call("host.list_commands"))
        self.assertIn("超时", ctx.exception.detail)
        self.assertIn("v5", ctx.exception.detail, "要指出是版本问题")
        self.assertEqual(client.stats["timeouts"], 1)
        self.assertEqual(client.pending_count, 0, "超时后不该留下悬挂登记")

    def test_send_failure_raises_immediately(self):
        def boom(frame):
            raise EOFError("管道已关闭")

        host_api.set_client(host_client.HostCapabilityClient(boom))
        with self.assertRaises(host_api.HostCapabilityMissing) as ctx:
            asyncio.run(host_api.call("host.list_commands"))
        self.assertIn("写帧失败", ctx.exception.detail)

    def test_deliver_unknown_request_id_returns_false(self):
        client = self.make()
        got = client.deliver(v5.HostResult(request_id="nope", ok=True))
        self.assertFalse(got, "无人认领的结果应返回 False（不是错误）")

    def test_fail_all_pending_wakes_waiters(self):
        client = self.make(timeout=30)
        host_api.set_client(client)

        async def go():
            task = asyncio.create_task(host_api.call("host.list_commands"))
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
        「Future attached to a different loop」。单线程测试永远抓不到。
        """
        import threading

        client = self.make(timeout=5)
        host_api.set_client(client)
        result_holder: list[object] = []

        async def go():
            task = asyncio.create_task(host_api.call("host.list_commands"))
            await asyncio.sleep(0)
            request_id = self.sent[0].request_id

            def deliver_from_other_thread():
                client.deliver(
                    v5.HostResult(request_id=request_id, ok=True, result={"count": 7})
                )

            th = threading.Thread(target=deliver_from_other_thread)
            th.start()
            th.join(timeout=5)
            result_holder.append(await asyncio.wait_for(task, timeout=5))

        asyncio.run(go())
        assert result_holder and result_holder[0]["count"] == 7

    def test_reset_restores_unsupported(self):
        host_api.set_client(self.make())
        self.assertTrue(host_api.supports("host.list_commands"))
        host_api.set_client(None)
        self.assertFalse(host_api.supports("host.list_commands"))


class FourActionsTests(unittest.TestCase):
    """四个动作在注入后真能调通（假客户端按动作回不同结果）。

    # 为什么要有这一组

    `InjectionTests` 验的是「通道通」，这一组验的是「四个动作各自能走完
    一次完整往返」—— 包括 `auth.resolve_tier` 那条**必须失败**的路径。
    两件事都要钉住：一个只会成功的测试会让「失败原因没传回来」这种缺陷
    一直藏着。
    """

    def setUp(self) -> None:
        host_api.reset_client()
        self.sent: list[v5.HostCall] = []
        self.client = host_client.HostCapabilityClient(self.sent.append, timeout=5)
        host_api.set_client(self.client)

    def tearDown(self) -> None:
        host_api.reset_client()

    def _run(self, action: str, answer: v5.HostResult | None = None, **params: Any) -> Any:
        """调一次动作，自动按 action 回一帧。返回结果或抛出的异常。"""
        delivered = {"done": False}

        async def go():
            task = asyncio.create_task(host_api.call(action, **params))
            await asyncio.sleep(0)
            self.assertEqual(len(self.sent), 1)
            call = self.sent.pop(0)
            reply = answer or v5.HostResult(
                request_id=call.request_id, ok=True, result={"echo": call.action}
            )
            reply.request_id = call.request_id
            self.client.deliver(reply)
            return await task

        try:
            return asyncio.run(go())
        except host_api.HostCapabilityMissing as exc:
            delivered["done"] = True
            return exc

    def test_list_commands_roundtrip(self):
        got = self._run("host.list_commands")
        self.assertIsInstance(got, dict)
        self.assertEqual(got["echo"], "host.list_commands")

    def test_list_personas_roundtrip(self):
        got = self._run("host.list_personas")
        self.assertEqual(got["echo"], "host.list_personas")

    def test_media_download_roundtrip(self):
        got = self._run(
            "media.download", url="http://x/a.png", target_path="cache/a.png"
        )
        self.assertEqual(got["echo"], "media.download")

    def test_resolve_tier_failure_is_a_missing_capability(self):
        """内核回 `ok=false` 时插件必须收到异常，且原因原样带回来。"""
        got = self._run(
            "auth.resolve_tier",
            answer=v5.HostResult(
                request_id="",
                ok=False,
                error="Jarvis 没有权限分级系统，需要先在配置里定义管理员",
            ),
            user_id="10086",
        )
        self.assertIsInstance(got, host_api.HostCapabilityMissing)
        self.assertEqual(got.action, "auth.resolve_tier")
        self.assertIn("没有权限分级系统", got.detail)
        # 参数名要带上（日志排障用）
        self.assertIn("user_id", got.params)


# --------------------------------------------------------------------------- #
# 真实子进程：Hello → HostCall → HostResult
# --------------------------------------------------------------------------- #


class RealSubprocessTests(unittest.TestCase):
    """真起进程跑一遍 ``Hello → HostCall → HostResult``。

    # 为什么非要起进程

    ``HostCapabilityClient`` 的兑现路径在**读循环**里
    （``on_host_result`` → ``deliver``）。假件只能证明「客户端会写一帧」，
    证明不了「读循环会把结果送回等待者」—— 而后者才是这条链的关键。
    """

    def _spawn(self):
        import subprocess
        import threading

        host_py = HOST_DIR / "host.py"
        proc = subprocess.Popen(
            [sys.executable, str(host_py), "--plugins-dir", str(HOST_DIR / "examples")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out: list[dict] = []
        err: list[str] = []
        lock = threading.Lock()

        def read_out():
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:  # pragma: no cover
                    continue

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
            proc.stdin.write(
                (json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8")
            )
            proc.stdin.flush()

        return proc, out, err, lock, t_out, t_err, write

    def test_host_call_roundtrip_over_stdio(self):
        """工具调 `host_api.call` → 宿主写 `host_call` → 内核回 `host_result`。

        # 判据

        - 宿主写出了 `host_call`，`action` / `params` 都对；
        - **工具结果里带着内核对回来的 result** —— 这证明读循环真的把结果
          兑现给了等待中的调用（整条链的关键一跳）。
        """
        plugin_dir = HOST_DIR / "examples" / "host_driver"
        if not (plugin_dir / "plugin.toml").exists():  # pragma: no cover
            self.skipTest("缺少 examples/host_driver")

        proc, out, err, lock, t_out, t_err, write = self._spawn()
        handled: list[dict] = []

        def feed_loop():
            """边读 out、边把 host_call 回掉 —— 模拟内核。"""
            deadline = time.time() + 20
            seen = 0
            while time.time() < deadline:
                with lock:
                    pending = [f for f in out[seen:] if f.get("type") == "host_call"]
                    seen = len(out)
                for call in pending:
                    handled.append(call)
                    write(
                        {
                            "type": "host_result",
                            "request_id": call["request_id"],
                            "ok": True,
                            "result": {
                                "commands": [{"name": "run_command"}],
                                "count": 1,
                                "echo_action": call["action"],
                            },
                            "error": "",
                        }
                    )
                with lock:
                    if any(f.get("type") == "tool_result" for f in out):
                        return
                time.sleep(0.05)

        import threading

        feeder = threading.Thread(target=feed_loop, daemon=True)
        feeder.start()

        try:
            write({"type": "hello", "protocol_version": 5, "wants": ["tools"]})
            write(
                {
                    "type": "tool_call",
                    "request_id": "t-h1",
                    "tool": "host_probe",
                    "arguments": {"action": "host.list_commands"},
                }
            )
            feeder.join(timeout=20)
            # 收尾：发 Bye **并且**关 stdin（见 test_v4 里那条注释：
            # 只发 Bye 宿主仍会阻塞在 readline 上）。
            write({"type": "bye", "reason": "test done"})
            if proc.stdin is not None:
                proc.stdin.close()
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:  # pragma: no cover
                proc.kill()
            t_out.join(timeout=3)
            t_err.join(timeout=3)

        err_text = "".join(err)
        with lock:
            types = [f.get("type") for f in out]

        self.assertIn("ready", types, err_text)
        self.assertTrue(
            handled, f"宿主没有写出 host_call。帧序列={types}\nstderr={err_text}"
        )
        call = handled[0]
        self.assertEqual(call["action"], "host.list_commands", f"{call}")
        self.assertEqual(call["params"], {}, f"{call}")

        with lock:
            results = [f for f in out if f.get("type") == "tool_result"]
        self.assertEqual(len(results), 1, f"帧序列={types}\nstderr={err_text}")
        self.assertTrue(results[0]["ok"], results[0])
        content = json.loads(results[0]["content"])
        self.assertTrue(content["ok"], content)
        self.assertEqual(content["action"], "host.list_commands")
        self.assertEqual(content["result"]["count"], 1)
        self.assertEqual(
            content["result"]["commands"][0]["name"],
            "run_command",
            "内核给的结果必须原样到插件层",
        )

    def test_failed_host_call_reaches_plugin_as_missing_capability(self):
        """内核回 `ok=false` → 插件收到 `HostCapabilityMissing`，原因在 detail 里。

        # 为什么要单独一条

        「成功路径通了」不代表「失败路径也把原因带回来了」。而
        `auth.resolve_tier` 的正确实现**就是失败**（Jarvis 没有权限分级），
        所以这条路径是这个动作的主路径，不是边缘情况。
        """
        plugin_dir = HOST_DIR / "examples" / "host_driver"
        if not (plugin_dir / "plugin.toml").exists():  # pragma: no cover
            self.skipTest("缺少 examples/host_driver")

        import threading

        proc, out, err, lock, t_out, t_err, write = self._spawn()
        handled: list[dict] = []
        reason = "Jarvis 没有权限分级系统，需要先在配置里定义管理员"

        def feed_loop():
            deadline = time.time() + 20
            seen = 0
            while time.time() < deadline:
                with lock:
                    pending = [f for f in out[seen:] if f.get("type") == "host_call"]
                    seen = len(out)
                for call in pending:
                    handled.append(call)
                    write(
                        {
                            "type": "host_result",
                            "request_id": call["request_id"],
                            "ok": False,
                            "result": None,
                            "error": reason,
                        }
                    )
                with lock:
                    if any(f.get("type") == "tool_result" for f in out):
                        return
                time.sleep(0.05)

        feeder = threading.Thread(target=feed_loop, daemon=True)
        feeder.start()

        try:
            write({"type": "hello", "protocol_version": 5, "wants": ["tools"]})
            write(
                {
                    "type": "tool_call",
                    "request_id": "t-h2",
                    "tool": "host_probe",
                    "arguments": {"action": "auth.resolve_tier", "user_id": "10086"},
                }
            )
            feeder.join(timeout=20)
            write({"type": "bye", "reason": "test done"})
            if proc.stdin is not None:
                proc.stdin.close()
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:  # pragma: no cover
                proc.kill()
            t_out.join(timeout=3)
            t_err.join(timeout=3)

        err_text = "".join(err)
        with lock:
            types = [f.get("type") for f in out]
            results = [f for f in out if f.get("type") == "tool_result"]

        self.assertTrue(handled, f"没有 host_call。帧序列={types}\nstderr={err_text}")
        self.assertEqual(handled[0]["action"], "auth.resolve_tier")
        self.assertEqual(handled[0]["params"]["user_id"], "10086")

        self.assertEqual(len(results), 1, f"帧序列={types}\nstderr={err_text}")
        # # 为什么 `tool_result.ok` 是 True 而不是 False
        #
        # `host_driver` 的 `host_probe` **捕获**了 `HostCapabilityMissing`
        # 并把它拆成结构化字段返回 —— 那是工具的正常行为（它跑完了，
        # 拿到了一个「内核说不行」的答案）。所以工具调用成功（ok=True），
        # 而**内容**里的 ok 是 False。
        #
        # 断言要在内容上：那里才是「插件真的看到了失败原因」的证据。
        self.assertTrue(results[0]["ok"], results[0])
        content = json.loads(results[0]["content"])
        self.assertFalse(content["ok"], content)
        self.assertEqual(content["action"], "auth.resolve_tier")
        self.assertIn("没有权限分级系统", content["detail"], content)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
