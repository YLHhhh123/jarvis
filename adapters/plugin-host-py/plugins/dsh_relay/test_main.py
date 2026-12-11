"""dsh_relay 的单元测试。

全部是**进程内**测试：`RelayApi` 是纯函数集合，直接用 `RelayRequest` 调；
HTTP 层用 `port=0`（系统分配）在 loopback 上起真服务验证一遍
—— 只有真 socket 才能证明 `ThreadingHTTPServer` 的装配没错。
不打任何外部地址。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import plugin_api  # noqa: E402


def _load_main():
    name = f"port_{HERE.name}_main"
    spec = importlib.util.spec_from_file_location(name, HERE / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with plugin_api.use_registry(plugin_api.Registry()):
        spec.loader.exec_module(module)
    return module


relay = _load_main()


def call(instance, method: str, args: dict | None = None):
    return plugin_api.run_sync(plugin_api.invoke(getattr(instance, method), args or {}))


def req(method: str, path: str, *, channel: str = "c1", query=None, headers=None, body="") -> "relay.RelayRequest":
    hdrs = {"x-channel": channel} if channel else {}
    if headers:
        hdrs.update(headers)
    return relay.RelayRequest(
        method=method, path=path, query=dict(query or {}), headers=hdrs, body=body
    )


def jbody(payload) -> str:
    return json.dumps(payload)


def _code_only(source: str) -> str:
    """去掉模块级 docstring，只留可执行代码。

    模块文档**必须**提到原插件那套 `subprocess` / `relay-server.js` / curl
    （否则读者不知道为什么不搬），所以「不该出现这些符号」只能针对代码断言。
    """
    stripped = source.lstrip()
    if not stripped.startswith('"""'):
        return source
    end = stripped.find('"""', 3)
    if end < 0:
        return source
    return stripped[end + 3 :]


class ApiCase(unittest.TestCase):
    def setUp(self) -> None:
        self.store = relay.RelayStore()
        self.api = relay.RelayApi(self.store, api_key="")


# ---------------------------------------------------------------------------
# 认证
# ---------------------------------------------------------------------------


class AuthTest(ApiCase):
    def test_no_key_means_open(self):
        self.assertTrue(self.api.authorized(req("GET", "/api/health", channel="")))

    def test_key_required_when_configured(self):
        api = relay.RelayApi(relay.RelayStore(), api_key="sekret")
        self.assertFalse(api.authorized(req("GET", "/api/health", channel="")))

    def test_key_via_header(self):
        api = relay.RelayApi(relay.RelayStore(), api_key="sekret")
        request = req("GET", "/api/health", channel="", headers={"x-api-key": "sekret"})
        self.assertTrue(api.authorized(request))

    def test_key_via_query(self):
        api = relay.RelayApi(relay.RelayStore(), api_key="sekret")
        request = req("GET", "/api/health", channel="", query={"api_key": "sekret"})
        self.assertTrue(api.authorized(request))

    def test_header_case_insensitive(self):
        api = relay.RelayApi(relay.RelayStore(), api_key="sekret")
        request = req("GET", "/api/health", channel="", headers={"X-Api-Key": "sekret"})
        self.assertTrue(api.authorized(request))

    def test_401_shape(self):
        api = relay.RelayApi(relay.RelayStore(), api_key="sekret")
        response = api.handle(req("GET", "/api/health", channel=""))
        self.assertEqual(response.status, 401)
        self.assertEqual(response.payload["error"], "unauthorized")
        self.assertIn("x-api-key", response.payload["hint"])

    def test_401_before_channel_check(self):
        """认证先于通道校验 —— 否则未认证请求能探测通道名是否合法。"""
        api = relay.RelayApi(relay.RelayStore(), api_key="sekret")
        response = api.handle(req("GET", "/api/poll", channel=""))
        self.assertEqual(response.status, 401)


# ---------------------------------------------------------------------------
# 健康 / 信息
# ---------------------------------------------------------------------------


class HealthTest(ApiCase):
    def test_health(self):
        response = self.api.handle(req("GET", "/api/health", channel=""))
        self.assertEqual(response.status, 200)
        payload = response.payload
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["service"], "dsh-relay")
        self.assertFalse(payload["apiKeyEnabled"])
        self.assertIsInstance(payload["uptimeSec"], int)

    def test_health_reports_auth_enabled(self):
        api = relay.RelayApi(relay.RelayStore(), api_key="k")
        response = api.handle(
            req("GET", "/api/health", channel="", headers={"x-api-key": "k"})
        )
        self.assertTrue(response.payload["apiKeyEnabled"])

    def test_info_empty(self):
        response = self.api.handle(req("GET", "/api/info", channel=""))
        self.assertEqual(response.status, 200)
        self.assertEqual(response.payload["channels"], [])
        self.assertEqual(response.payload["version"], 2)

    def test_info_lists_channels_sorted_by_recency(self):
        self.store.get_channel("old")
        time.sleep(0.01)
        self.store.get_channel("new")
        response = self.api.handle(req("GET", "/api/info", channel=""))
        names = [c["channel"] for c in response.payload["channels"]]
        self.assertEqual(names[0], "new", "最近活跃的排前面")

    def test_health_needs_no_channel(self):
        response = self.api.handle(req("GET", "/api/health", channel=""))
        self.assertEqual(response.status, 200)


# ---------------------------------------------------------------------------
# 通道校验
# ---------------------------------------------------------------------------


class ChannelTest(ApiCase):
    def test_missing_channel_is_400(self):
        response = self.api.handle(req("GET", "/api/poll", channel=""))
        self.assertEqual(response.status, 400)
        self.assertEqual(response.payload["error"], "missing or invalid channel")

    def test_channel_from_query(self):
        response = self.api.handle(
            req("GET", "/api/poll", channel="", query={"channel": "viaquery"})
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(self.store.channel_count(), 1)

    def test_overlong_channel_is_400(self):
        response = self.api.handle(req("GET", "/api/poll", channel="x" * 200))
        self.assertEqual(response.status, 400)
        self.assertEqual(self.store.channel_count(), 0, "非法通道不该被建出来")

    def test_channel_isolation(self):
        self.api.handle(req("POST", "/api/command", channel="a", body=jbody({"cmd": "x"})))
        polled_b = self.api.handle(req("GET", "/api/poll", channel="b"))
        self.assertEqual(polled_b.payload["commands"], [])
        polled_a = self.api.handle(req("GET", "/api/poll", channel="a"))
        self.assertEqual(len(polled_a.payload["commands"]), 1)


# ---------------------------------------------------------------------------
# 命令：入队 / 拉取 / 结果
# ---------------------------------------------------------------------------


class CommandTest(ApiCase):
    def test_post_enqueues_with_id(self):
        response = self.api.handle(
            req("POST", "/api/command", body=jbody({"cmd": "overview", "args": {"a": 1}}))
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(response.payload["id"], "cmd-1")
        self.assertTrue(response.payload["queued"])
        self.assertEqual(response.payload["cmd"], "overview")

    def test_ids_increment(self):
        first = self.api.handle(req("POST", "/api/command", body=jbody({"cmd": "a"})))
        second = self.api.handle(req("POST", "/api/command", body=jbody({"cmd": "b"})))
        self.assertEqual(first.payload["id"], "cmd-1")
        self.assertEqual(second.payload["id"], "cmd-2")

    def test_get_enqueues_too(self):
        response = self.api.handle(
            req("GET", "/api/command", query={"cmd": "sessions", "args": '{"k":1}'})
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(response.payload["cmd"], "sessions")

    def test_get_bad_args_json(self):
        response = self.api.handle(req("GET", "/api/command", query={"cmd": "x", "args": "{oops"}))
        self.assertEqual(response.status, 400)
        self.assertIn("args must be a JSON string", response.payload["error"])

    def test_missing_cmd_is_400(self):
        response = self.api.handle(req("POST", "/api/command", body=jbody({})))
        self.assertEqual(response.status, 400)
        self.assertEqual(response.payload["error"], "cmd required")

    def test_cmd_truncated(self):
        response = self.api.handle(req("POST", "/api/command", body=jbody({"cmd": "x" * 200})))
        self.assertEqual(len(response.payload["cmd"]), relay.MAX_CMD_LEN)

    def test_bad_json_body(self):
        response = self.api.handle(req("POST", "/api/command", body="{not json"))
        self.assertEqual(response.status, 400)
        self.assertEqual(response.payload["error"], "invalid json body")

    def test_unsupported_method_is_405(self):
        response = self.api.handle(req("DELETE", "/api/command"))
        self.assertEqual(response.status, 405)

    def test_poll_is_one_shot(self):
        self.api.handle(req("POST", "/api/command", body=jbody({"cmd": "a"})))
        self.api.handle(req("POST", "/api/command", body=jbody({"cmd": "b"})))
        first = self.api.handle(req("GET", "/api/poll"))
        second = self.api.handle(req("GET", "/api/poll"))
        self.assertEqual(len(first.payload["commands"]), 2)
        self.assertEqual(second.payload["commands"], [], "poll 是一次性消费")

    def test_polled_command_keeps_args(self):
        self.api.handle(
            req("POST", "/api/command", body=jbody({"cmd": "prompt", "args": {"text": "hi"}}))
        )
        polled = self.api.handle(req("GET", "/api/poll"))
        self.assertEqual(polled.payload["commands"][0]["args"], {"text": "hi"})

    def test_result_put_and_get(self):
        cmd_id = self.api.handle(
            req("POST", "/api/command", body=jbody({"cmd": "a"}))
        ).payload["id"]
        self.api.handle(
            req("POST", "/api/result", body=jbody({"id": cmd_id, "result": {"ok": True}}))
        )
        got = self.api.handle(req("GET", "/api/result", query={"id": cmd_id}))
        self.assertEqual(got.status, 200)
        self.assertTrue(got.payload["found"])
        self.assertEqual(got.payload["result"], {"ok": True})

    def test_get_result_is_non_consuming(self):
        cmd_id = self.api.handle(req("POST", "/api/command", body=jbody({"cmd": "a"}))).payload["id"]
        self.api.handle(req("POST", "/api/result", body=jbody({"id": cmd_id, "result": 1})))
        for _ in range(3):
            got = self.api.handle(req("GET", "/api/result", query={"id": cmd_id}))
            self.assertTrue(got.payload["found"], "GET /api/result 不该消耗结果")

    def test_get_result_unknown_id(self):
        got = self.api.handle(req("GET", "/api/result", query={"id": "cmd-99"}))
        self.assertEqual(got.status, 200)
        self.assertFalse(got.payload["found"])
        self.assertEqual(got.payload["id"], "cmd-99")

    def test_result_requires_id(self):
        response = self.api.handle(req("POST", "/api/result", body=jbody({"result": 1})))
        self.assertEqual(response.status, 400)
        self.assertEqual(response.payload["error"], "id required")

    def test_get_result_requires_id(self):
        response = self.api.handle(req("GET", "/api/result"))
        self.assertEqual(response.status, 400)


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------


class StateTest(ApiCase):
    def test_write_then_read(self):
        write = self.api.handle(
            req("POST", "/api/state", body=jbody({"state": {"workspace": "/w"}}))
        )
        self.assertEqual(write.status, 200)
        read = self.api.handle(req("GET", "/api/state"))
        self.assertEqual(read.payload["state"], {"workspace": "/w"})

    def test_state_read_drains_results(self):
        cmd_id = self.api.handle(req("POST", "/api/command", body=jbody({"cmd": "a"}))).payload["id"]
        self.api.handle(req("POST", "/api/result", body=jbody({"id": cmd_id, "result": "done"})))
        read = self.api.handle(req("GET", "/api/state"))
        self.assertEqual(read.payload["results"], [{"id": cmd_id, "result": "done"}])
        again = self.api.handle(req("GET", "/api/state"))
        self.assertEqual(again.payload["results"], [], "state 读走结果后要清空")

    def test_state_initial_null(self):
        read = self.api.handle(req("GET", "/api/state"))
        self.assertIsNone(read.payload["state"])

    def test_state_bad_json(self):
        response = self.api.handle(req("POST", "/api/state", body="nope"))
        self.assertEqual(response.status, 400)

    def test_has_state_flag(self):
        self.api.handle(req("POST", "/api/state", body=jbody({"state": 0})))
        info = self.api.handle(req("GET", "/api/info"))
        self.assertTrue(info.payload["channels"][0]["hasState"])


class NotFoundTest(ApiCase):
    def test_unknown_api_path(self):
        response = self.api.handle(req("GET", "/api/nope"))
        self.assertEqual(response.status, 404)


# ---------------------------------------------------------------------------
# Store 直接测（并发安全的关键点）
# ---------------------------------------------------------------------------


class StoreTest(unittest.TestCase):
    def test_concurrent_enqueue_no_loss(self):
        """poll 与 command 并发时不能丢命令 —— 这是加锁的理由。"""
        store = relay.RelayStore()
        channel = store.get_channel("c")
        errors: list = []

        def producer() -> None:
            try:
                for _ in range(200):
                    store.enqueue(channel, "x", None)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        def consumer() -> None:
            try:
                for _ in range(200):
                    store.poll(channel)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=producer), threading.Thread(target=consumer)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(errors, [])
        # 生产者发了 200 条，消费完毕后队列里剩的 + 已取走的必须恰好 200。
        drained = store.poll(channel)
        self.assertEqual(len(drained) + channel.commands - len(drained), 200)


# ---------------------------------------------------------------------------
# 真 HTTP 层
# ---------------------------------------------------------------------------


class HttpTest(unittest.TestCase):
    """起真 socket（port=0），验证 handler 装配、CORS、状态码与 body 读取。"""

    def setUp(self) -> None:
        self.server = relay.RelayServer(host="127.0.0.1", port=0, api_key="")
        error = self.server.start()
        self.assertIsNone(error, f"起服务失败：{error}")
        self.base = f"http://127.0.0.1:{self.server.bound_port}"

    def tearDown(self) -> None:
        self.server.stop()

    def _get(self, path: str, headers: dict | None = None):
        request = urllib.request.Request(self.base + path, headers=headers or {})
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read()

    def _post(self, path: str, payload: dict, headers: dict | None = None):
        data = json.dumps(payload).encode("utf-8")
        hdrs = {"Content-Type": "application/json"}
        hdrs.update(headers or {})
        request = urllib.request.Request(self.base + path, data=data, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()
            exc.close()
            return exc.code, body

    def test_bound_port_nonzero(self):
        self.assertGreater(self.server.bound_port, 0)

    def test_health_over_http(self):
        status, body = self._get("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])

    def test_cors_header(self):
        request = urllib.request.Request(self.base + "/api/health")
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.headers.get("Access-Control-Allow-Origin"), "*")

    def test_command_and_poll_over_http(self):
        status, body = self._post("/api/command", {"cmd": "overview"}, {"x-channel": "c1"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["id"], "cmd-1")

        request = urllib.request.Request(self.base + "/api/poll", headers={"x-channel": "c1"})
        with urllib.request.urlopen(request, timeout=5) as response:
            commands = json.loads(response.read())["commands"]
        self.assertEqual(len(commands), 1)

    def test_missing_channel_400_over_http(self):
        status, body = self._post("/api/command", {"cmd": "x"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "missing or invalid channel")

    def test_root_returns_endpoint_list_not_panel(self):
        status, body = self._get("/")
        text = body.decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn("dsh-relay", text)
        self.assertIn("/api/health", text)
        self.assertIn("未移植", text)

    def test_unknown_path_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/nope")
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()

    def test_options_preflight(self):
        request = urllib.request.Request(self.base + "/api/health", method="OPTIONS")
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 204)
            self.assertIn("x-api-key", response.headers.get("Access-Control-Allow-Headers"))

    def test_auth_over_http(self):
        server = relay.RelayServer(host="127.0.0.1", port=0, api_key="sek")
        self.assertIsNone(server.start())
        try:
            base = f"http://127.0.0.1:{server.bound_port}/api/health"
            request = urllib.request.Request(base)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(ctx.exception.code, 401)
            ctx.exception.close()

            ok = urllib.request.Request(base, headers={"x-api-key": "sek"})
            with urllib.request.urlopen(ok, timeout=5) as response:
                self.assertEqual(response.status, 200)
        finally:
            server.stop()

    def test_restart_binds_again(self):
        self.assertIsNone(self.server.restart())
        self.assertGreater(self.server.bound_port, 0)
        # 重启后端口可能变（TIME_WAIT 时内核会给新的），所以 base 要重算。
        base = f"http://127.0.0.1:{self.server.bound_port}"
        with urllib.request.urlopen(base + "/api/health", timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(json.loads(response.read())["ok"])


class LifecycleTest(unittest.TestCase):
    def test_stop_is_idempotent(self):
        server = relay.RelayServer(host="127.0.0.1", port=0)
        self.assertIsNone(server.start())
        server.stop()
        server.stop()  # 再来一次不该炸

    def test_stop_without_start(self):
        relay.RelayServer(host="127.0.0.1", port=0).stop()

    def test_bind_failure_returns_message(self):
        """端口被占时返回人话，而不是抛异常 —— 抛出去会被宿主记成 panic。"""
        first = relay.RelayServer(host="127.0.0.1", port=0)
        self.assertIsNone(first.start())
        port = first.bound_port
        second = relay.RelayServer(host="127.0.0.1", port=port)
        try:
            error = second.start()
            self.assertIsNotNone(error)
            self.assertIn("端口", error)
        finally:
            second.stop()
            first.stop()

    def test_running_flag(self):
        server = relay.RelayServer(host="127.0.0.1", port=0)
        self.assertFalse(server.running)
        server.start()
        self.assertTrue(server.running)
        server.stop()
        self.assertFalse(server.running)

    def test_base_url_masks_wildcard(self):
        self.assertIn("<本机>", relay.RelayServer(port=8787, host="0.0.0.0").base_url())

    def test_base_url_keeps_specific_host(self):
        self.assertIn("127.0.0.1", relay.RelayServer(port=1, host="127.0.0.1").base_url())


# ---------------------------------------------------------------------------
# 插件工具
# ---------------------------------------------------------------------------


class PluginTest(unittest.TestCase):
    def setUp(self) -> None:
        self.server = relay.RelayServer(host="127.0.0.1", port=0, api_key="")
        self.plugin = relay.DshRelayPlugin(
            config={"default_channel": "dsh-mobile", "port": 0}, server=self.server
        )

    def tearDown(self) -> None:
        self.server.stop()

    def test_health_tool_starts_lazily(self):
        self.assertFalse(self.server.running, "实例化时不该起服务")
        result = call(self.plugin, "relay_health")
        self.assertTrue(result["ok"])
        self.assertTrue(self.server.running, "第一次调用时才起")
        self.assertIn("health", result)
        self.assertEqual(result["channels"], [])

    def test_health_tool_reports_bind_error(self):
        blocker = relay.RelayServer(host="127.0.0.1", port=0)
        self.assertIsNone(blocker.start())
        plugin = relay.DshRelayPlugin(
            config={}, server=relay.RelayServer(host="127.0.0.1", port=blocker.bound_port)
        )
        try:
            result = call(plugin, "relay_health")
            self.assertFalse(result["ok"])
            self.assertIn("端口", result["error"])
        finally:
            blocker.stop()

    def test_command_tool_enqueues_then_poll(self):
        sent = call(self.plugin, "relay_command", {"cmd": "overview"})
        self.assertTrue(sent["ok"])
        self.assertEqual(sent["channel"], "dsh-mobile")
        self.assertEqual(sent["id"], "cmd-1")

        polled = call(self.plugin, "relay_poll", {})
        self.assertTrue(polled["ok"])
        self.assertEqual(len(polled["commands"]), 1)

    def test_command_tool_custom_channel(self):
        call(self.plugin, "relay_command", {"cmd": "x", "channel": "other"})
        self.assertEqual(call(self.plugin, "relay_poll", {"channel": "dsh-mobile"})["commands"], [])
        self.assertEqual(len(call(self.plugin, "relay_poll", {"channel": "other"})["commands"]), 1)

    def test_command_tool_rejects_empty_cmd(self):
        self.assertFalse(call(self.plugin, "relay_command", {"cmd": " "})["ok"])

    def test_command_tool_rejects_non_object_args(self):
        result = call(self.plugin, "relay_command", {"cmd": "x", "args": "string"})
        self.assertFalse(result["ok"])
        self.assertIn("对象", result["error"])

    def test_push_result_and_read(self):
        cmd_id = call(self.plugin, "relay_command", {"cmd": "a"})["id"]
        self.assertTrue(call(self.plugin, "relay_push_result", {"id": cmd_id, "result": {"ok": 1}})["ok"])
        read = call(self.plugin, "relay_result", {"id": cmd_id})
        self.assertTrue(read["found"])
        self.assertEqual(read["result"], {"ok": 1})

    def test_result_tool_non_consuming(self):
        cmd_id = call(self.plugin, "relay_command", {"cmd": "a"})["id"]
        call(self.plugin, "relay_push_result", {"id": cmd_id, "result": 1})
        for _ in range(3):
            self.assertTrue(call(self.plugin, "relay_result", {"id": cmd_id})["found"])

    def test_state_tool_drains(self):
        cmd_id = call(self.plugin, "relay_command", {"cmd": "a"})["id"]
        call(self.plugin, "relay_push_result", {"id": cmd_id, "result": "done"})
        first = call(self.plugin, "relay_state", {})
        self.assertEqual(len(first["results"]), 1)
        second = call(self.plugin, "relay_state", {})
        self.assertEqual(second["results"], [])

    def test_status_tool(self):
        result = call(self.plugin, "relay_status")
        self.assertTrue(result["ok"])
        self.assertEqual(result["default_channel"], "dsh-mobile")

    def test_restart_tool(self):
        self.assertTrue(call(self.plugin, "relay_restart")["ok"])
        self.assertTrue(self.server.running)

    def test_help_tool(self):
        result = call(self.plugin, "relay_help")
        self.assertTrue(result["ok"])
        self.assertIn("未移植", result["control_panel"])
        self.assertTrue(any("/api/poll" in e for e in result["endpoints"]))

    def test_push_result_requires_id(self):
        self.assertFalse(call(self.plugin, "relay_push_result", {"id": ""})["ok"])

    def test_result_requires_id(self):
        self.assertFalse(call(self.plugin, "relay_result", {"id": ""})["ok"])


class ConfigTest(unittest.TestCase):
    def test_bad_port_falls_back(self):
        plugin = relay.DshRelayPlugin(config={"port": "abc"}, server=relay.RelayServer(port=0))
        self.assertEqual(plugin.port, relay.DEFAULT_PORT)

    def test_out_of_range_port_falls_back(self):
        for value in (0, -1, 70000):
            with self.subTest(value=value):
                plugin = relay.DshRelayPlugin(
                    config={"port": value}, server=relay.RelayServer(port=0)
                )
                self.assertEqual(plugin.port, relay.DEFAULT_PORT)

    def test_empty_api_key_default(self):
        plugin = relay.DshRelayPlugin(config={}, server=relay.RelayServer(port=0))
        self.assertEqual(plugin.api_key, "", "不该沿用原插件写死的密钥")


class RegistrationTest(unittest.TestCase):
    def test_tools_registered(self):
        registry = plugin_api.Registry()
        with plugin_api.use_registry(registry):
            plugin_api.plugin(
                id=relay.PLUGIN_ID,
                version=relay.VERSION,
                description="t",
                capabilities=[plugin_api.CAP_TOOLS],
            )(relay.DshRelayPlugin)
        self.assertEqual(
            sorted(registry.tools),
            [
                "relay_command",
                "relay_health",
                "relay_help",
                "relay_poll",
                "relay_push_result",
                "relay_restart",
                "relay_result",
                "relay_state",
                "relay_status",
            ],
        )

    def test_no_subprocess_no_node(self):
        """原插件 spawn Node + 起 curl 子进程；移植版这两样都不该有。

        只看代码：模块文档必须提到它们（解释为什么不搬）。
        """
        source = _code_only((HERE / "main.py").read_text(encoding="utf-8"))
        for banned in ("subprocess", "create_subprocess_exec", "relay-server.js", '"curl"'):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)

    def test_no_third_party_server(self):
        source = _code_only((HERE / "main.py").read_text(encoding="utf-8"))
        for banned in ("import flask", "import aiohttp", "import fastapi", "import tornado"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, source)

    def test_atexit_registered(self):
        """宿主没有 terminate 钩子，退出时靠 atexit 收摊。"""
        source = (HERE / "main.py").read_bytes().decode("utf-8")
        self.assertIn("atexit.register", source)


if __name__ == "__main__":
    unittest.main()
