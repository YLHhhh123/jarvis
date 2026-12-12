"""平台动作的**真实 HTTP 端到端**测试：真起 aiohttp，真发 POST，真断言线上形状。

# 这一组补的是哪一段

``test_actions.py`` 用的是**直接调 handler**（``await handler.call(...)``）——
它证明「翻译与校验对了」，但证明不了：

- 动作名与参数真的能过 HTTP 进到适配器（JSON 编码、中文、bytes 载体）；
- 适配器返回 ``ok:false`` 时，插件那侧拿到的是**带原因**的失败
  （而不是一个空结果或超时）；
- 24 个动作的请求体形状与执行部约定的一致（``{"action":..., "params":...}``）。

失败的现场恰恰在那里：``bytes`` 进不了 JSON（要么炸、要么变成字符串
``"b'...'"``），中文按字符数算 ``Content-Length`` 会截断，``ok:false`` 被
翻译成 4xx 会让执行部把它当可重试错误。

# 怎么测

每条用例起一个**真的** ``aiohttp`` 应用（``make_action_app``），挂一个假平台，
让它把收到的 ``(action, params)`` 记下来并回一个固定结果。然后断言：

1. 平台**真的收到了**（不是 handler 内部短路径）；
2. 收到的 ``params`` 与调用一致（含类型）；
3. 失败路径的 ``ok:false`` + ``error`` 里带得回原始原因。

# 假平台为什么要「实现 call_action」

不实现的话，每个平台专属动作都会在框架层被正确拒掉（那也是被测行为之一），
但**「翻译对了没有」就没被验**。所以这里给假平台一个通用的
``call_action``，把原生方法名与参数原样记下来 —— 断言它等于映射表里
声明的那一个。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Mapping

import pytest
from aiohttp.test_utils import TestClient, TestServer

_CORE_ROOT = Path(__file__).resolve().parent.parent
if str(_CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CORE_ROOT))

from jarvis_adapter.action_server import ACTION_PATH, make_action_app  # noqa: E402
from jarvis_adapter.actions import (  # noqa: E402
    QQ_ACTIONS,
    TELEGRAM_ACTIONS,
    PlatformActionHandler,
)
from jarvis_adapter.message import OutgoingMedia, OutgoingMessage  # noqa: E402
from jarvis_adapter.plugin import AdapterPlugin  # noqa: E402

ADAPTER_ID = "e2e"
PATH = ACTION_PATH.format(adapter_id=ADAPTER_ID)


class RecordingPlatform(AdapterPlugin):
    """假平台：记录 ``send`` / ``send_media`` / ``call_action`` 三种出口收到的东西。

    ``native_result`` 决定 ``call_action`` 回什么（默认给一个带 ``role`` 的
    映射，因为 ``qq.get_group_member_role`` 要做投影）。
    """

    name = "qq"
    version = "1.0.0"

    def __init__(
        self,
        *,
        name: str = "qq",
        native_result: Any = None,
        fail_with: Exception | None = None,
    ) -> None:
        super().__init__()
        self.name = name
        self.sent: list[OutgoingMessage] = []
        self.media_sent: list[OutgoingMessage] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._native_result = (
            native_result if native_result is not None else {"role": "admin", "message_id": 7}
        )
        self._fail_with = fail_with

    async def start(self) -> None:  # pragma: no cover
        pass

    async def stop(self) -> None:  # pragma: no cover
        pass

    async def send(self, msg: OutgoingMessage) -> None:
        if self._fail_with is not None:
            raise self._fail_with
        self.sent.append(msg)

    @property
    def supports_media(self) -> bool:
        return True

    async def send_media(self, msg: OutgoingMessage) -> None:
        if self._fail_with is not None:
            raise self._fail_with
        self.media_sent.append(msg)

    async def call_action(self, name: str, params: Any) -> Any:
        if self._fail_with is not None:
            raise self._fail_with
        self.calls.append((name, dict(params or {})))
        return self._native_result


class BarePlatform(AdapterPlugin):
    """什么都没实现的平台：用来验「不支持时说的是什么」。"""

    name = "bareplat"
    version = "1.0.0"

    async def start(self) -> None:  # pragma: no cover
        pass

    async def stop(self) -> None:  # pragma: no cover
        pass

    async def send(self, msg: OutgoingMessage) -> None:  # pragma: no cover
        raise AssertionError("不该走到 send")


@pytest.fixture
async def qq_client():
    plugin = RecordingPlatform()
    app = make_action_app(PlatformActionHandler(plugin), adapter_id=ADAPTER_ID)
    async with TestClient(TestServer(app)) as c:
        c.plugin = plugin  # type: ignore[attr-defined]
        yield c


@pytest.fixture
async def tg_client():
    plugin = RecordingPlatform(name="telegram")
    app = make_action_app(PlatformActionHandler(plugin), adapter_id=ADAPTER_ID)
    async with TestClient(TestServer(app)) as c:
        c.plugin = plugin  # type: ignore[attr-defined]
        yield c


@pytest.fixture
async def bare_client():
    plugin = BarePlatform()
    app = make_action_app(PlatformActionHandler(plugin), adapter_id=ADAPTER_ID)
    async with TestClient(TestServer(app)) as c:
        c.plugin = plugin  # type: ignore[attr-defined]
        yield c


async def post(client, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
    resp = await client.post(PATH, json={"action": action, "params": dict(params)})
    assert resp.status == 200, f"{action}: 动作通道不该用 4xx 表达业务失败"
    return await resp.json()


# --------------------------------------------------------------------------- #
# 通用动作（4 个）
# --------------------------------------------------------------------------- #


class TestGenericActionsOverHttp:
    async def test_send_text(self, qq_client):
        body = await post(qq_client, "message.send_text", {"chat_id": "123", "text": "你好"})
        assert body["ok"] is True
        assert body["result"]["sent"] is True
        sent = qq_client.plugin.sent
        assert len(sent) == 1
        assert sent[0].channel_id == "123"
        assert sent[0].text == "你好", "中文过 HTTP 后不该变形"

    async def test_send_image_url_carrier(self, qq_client):
        body = await post(
            qq_client,
            "message.send_image",
            {"chat_id": "1", "image": "https://x.example/a.png", "caption": "看图"},
        )
        assert body["ok"] is True
        assert body["result"]["kind"] == "image"
        media = qq_client.plugin.media_sent[0].media[0]
        assert media.url == "https://x.example/a.png", "http(s) 应落成 url 载体"
        assert media.caption == "看图"
        assert media.kind == "image"

    async def test_send_image_local_path_carrier(self, qq_client):
        body = await post(
            qq_client, "message.send_image", {"chat_id": "1", "image": "C:/tmp/a.png"}
        )
        assert body["ok"] is True
        assert qq_client.plugin.media_sent[0].media[0].path == "C:/tmp/a.png"

    async def test_send_file(self, qq_client):
        body = await post(
            qq_client,
            "message.send_file",
            {"chat_id": "1", "file": "https://x.example/report.pdf", "filename": "报告.pdf"},
        )
        assert body["ok"] is True
        assert body["result"]["kind"] == "file"
        media = qq_client.plugin.media_sent[0].media[0]
        assert media.kind == "file"
        assert media.filename == "报告.pdf"

    async def test_session_context(self, qq_client):
        body = await post(qq_client, "session.context", {"session_id": "qq:group:42"})
        assert body["ok"] is True
        assert body["result"]["group_id"] == "42"
        assert body["result"]["is_group"] is True

    async def test_bytes_carrier_cannot_be_sent_and_that_is_the_point(self, qq_client):
        """``bytes`` 过不了 JSON：请求在**客户端**就编不出来。

        这条刻意断言「编码失败」而不是「服务端 400」—— 两者都是可接受的
        失败，但真实发生的是前者：``json.dumps`` 直接抛 ``TypeError``。
        关键是**不能**静默把字节变成 ``"b'...'"`` 字符串发出去（那会让平台
        收到一个不存在文件的路径，症状完全对不上原因）。

        所以动作参数的约定是「载体只放 str（URL 或路径）」；真要传字节，
        走 ``OutgoingMedia.data``（适配器内部路径，不过 HTTP 这条线）。
        """
        with pytest.raises(TypeError) as ctx:
            await qq_client.post(
                PATH,
                json={
                    "action": "message.send_image",
                    "params": {"chat_id": "1", "image": b"\x89PNG"},
                },
            )
        assert "not JSON serializable" in str(ctx.value)
        assert qq_client.plugin.media_sent == [], "坏请求不该走到平台"


# --------------------------------------------------------------------------- #
# QQ 专属（9 个：每个都要对上 OneBot 原生 action 名 + 参数）
# --------------------------------------------------------------------------- #


class TestQqActionsOverHttp:
    @pytest.mark.parametrize("action", sorted(QQ_ACTIONS))
    async def test_every_qq_action_reaches_native_call(self, qq_client, action):
        from jarvis_adapter.actions import ACTION_PARAMS

        params = _sample(action, ACTION_PARAMS.get(action, ()))
        body = await post(qq_client, action, params)
        assert body["ok"] is True, f"{action}: {body.get('error')}"
        assert qq_client.plugin.calls, f"{action} 没发到平台"
        native, payload = qq_client.plugin.calls[0]
        assert native == QQ_ACTIONS[action][0], (
            f"{action} 翻译成了 {native!r}，映射表说该是 {QQ_ACTIONS[action][0]!r}"
        )
        # 载荷必须**等于映射表里那个翻译函数对同一份参数的结果** ——
        # 这样断言不依赖「参数原样透传」，能容下 `longnick → longNick`、
        # `image → file`、`文本 → at 段数组` 这些真实重命名。
        translate = QQ_ACTIONS[action][1]
        expected = dict(params) if translate is None else translate(params)
        assert payload == expected, f"{action} 的载荷不对：{payload} != {expected}"

    async def test_send_group_at_all_builds_at_segment(self, qq_client):
        await post(qq_client, "qq.send_group_at_all", {"group_id": "9", "text": "开会"})
        native, payload = qq_client.plugin.calls[0]
        assert native == "send_group_msg"
        assert payload["group_id"] == "9"
        assert payload["message"][0] == {"type": "at", "data": {"qq": "all"}}
        assert payload["message"][1] == {"type": "text", "data": {"text": "开会"}}

    async def test_get_group_member_role_projects_role(self, qq_client):
        """平台回整个成员对象，动作只回 ``role`` —— 插件要的是那个字段。"""
        body = await post(
            qq_client, "qq.get_group_member_role", {"group_id": "9", "user_id": "77"}
        )
        assert body["ok"] is True
        assert body["result"] == "admin", f"应当投影成 role 字符串，实际 {body['result']!r}"

    async def test_send_like_passes_times(self, qq_client):
        await post(qq_client, "qq.send_like", {"user_id": "77", "times": 10})
        native, payload = qq_client.plugin.calls[0]
        assert native == "send_like"
        assert payload == {"user_id": "77", "times": 10}

    async def test_set_qq_avatar_maps_image_to_file(self, qq_client):
        """OneBot 那边这个动作的参数名是 ``file``，不是 ``image``。"""
        await post(qq_client, "qq.set_qq_avatar", {"image": "https://x.example/a.png"})
        assert qq_client.plugin.calls[0][1] == {"file": "https://x.example/a.png"}

    async def test_set_self_longnick_maps_longNick(self, qq_client):
        """OneBot 用驼峰 ``longNick`` —— 拼错会静默无效。"""
        await post(qq_client, "qq.set_self_longnick", {"longnick": "今天也在线"})
        assert qq_client.plugin.calls[0][1] == {"longNick": "今天也在线"}

    async def test_missing_required_param_reports_which(self, qq_client):
        body = await post(qq_client, "qq.send_like", {"user_id": "77"})
        assert body["ok"] is False
        assert "times" in body["error"]
        assert qq_client.plugin.calls == [], "参数不全时一条都不该发到平台"


# --------------------------------------------------------------------------- #
# Telegram 专属（8 个）
# --------------------------------------------------------------------------- #


class TestTelegramActionsOverHttp:
    @pytest.mark.parametrize("action", sorted(TELEGRAM_ACTIONS))
    async def test_every_telegram_action_reaches_native_call(self, tg_client, action):
        from jarvis_adapter.actions import ACTION_PARAMS

        params = _sample(action, ACTION_PARAMS.get(action, ()))
        body = await post(tg_client, action, params)
        assert body["ok"] is True, f"{action}: {body.get('error')}"
        native, payload = tg_client.plugin.calls[0]
        assert native == TELEGRAM_ACTIONS[action][0]

    async def test_set_message_reaction_empty_emoji_clears(self, tg_client):
        """emoji 为空 = 撤销：Bot API 用**空数组**表达，不是缺字段。"""
        await post(
            tg_client,
            "telegram.set_message_reaction",
            {"chat_id": "1", "message_id": 3, "emoji": ""},
        )
        payload = tg_client.plugin.calls[0][1]
        assert payload["reaction"] == [], "撤销反应必须发空数组"

    async def test_set_message_reaction_with_emoji(self, tg_client):
        await post(
            tg_client,
            "telegram.set_message_reaction",
            {"chat_id": "1", "message_id": 3, "emoji": "👍"},
        )
        payload = tg_client.plugin.calls[0][1]
        assert payload["reaction"] == [{"type": "emoji", "emoji": "👍"}]

    async def test_send_poll_wraps_options(self, tg_client):
        await post(
            tg_client,
            "telegram.send_poll",
            {"chat_id": "1", "question": "吃什么", "options": ["面", "饭"]},
        )
        payload = tg_client.plugin.calls[0][1]
        assert payload["options"] == [{"text": "面"}, {"text": "饭"}]

    async def test_pin_is_silent(self, tg_client):
        """群置顶默认静默：不静默会打扰所有人。"""
        await post(tg_client, "telegram.pin_chat_message", {"chat_id": "1", "message_id": 5})
        assert tg_client.plugin.calls[0][1]["disable_notification"] is True

    async def test_send_url_button_builds_inline_keyboard(self, tg_client):
        await post(
            tg_client,
            "telegram.send_url_button",
            {"chat_id": "1", "text": "打开", "url": "https://x.example"},
        )
        native, payload = tg_client.plugin.calls[0]
        assert native == "sendMessage"
        assert payload["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://x.example"

    async def test_set_my_commands_wraps_commands(self, tg_client):
        await post(
            tg_client,
            "telegram.set_my_commands",
            {"commands": [{"command": "start", "description": "开始"}]},
        )
        payload = tg_client.plugin.calls[0][1]
        assert payload["commands"] == [{"command": "start", "description": "开始"}]
        assert payload["scope"] == {"type": "default"}


# --------------------------------------------------------------------------- #
# 失败路径：适配器抛错 → 插件拿到带原因 ok:false
# --------------------------------------------------------------------------- #


class TestFailurePathsOverHttp:
    async def test_platform_exception_becomes_ok_false_with_reason(self):
        plugin = RecordingPlatform(fail_with=RuntimeError("群号不存在或机器人不在群里"))
        app = make_action_app(PlatformActionHandler(plugin), adapter_id=ADAPTER_ID)
        async with TestClient(TestServer(app)) as c:
            body = await post(c, "message.send_text", {"chat_id": "999", "text": "hi"})
        assert body["ok"] is False
        assert "群号不存在" in body["error"], "平台给的原始原因必须原样带回来"

    async def test_native_action_failure_is_reported_with_catalog_name(self):
        plugin = RecordingPlatform(fail_with=RuntimeError("点赞已达上限"))
        app = make_action_app(PlatformActionHandler(plugin), adapter_id=ADAPTER_ID)
        async with TestClient(TestServer(app)) as c:
            body = await post(c, "qq.send_like", {"user_id": "1", "times": 10})
        assert body["ok"] is False
        # 报错里的动作名必须是 CATALOG 名，插件按它判断降级
        assert "qq.send_like" in body["error"], body["error"]
        assert "点赞已达上限" in body["error"]

    async def test_media_on_platform_without_transport_says_what_is_missing(self):
        plugin = BarePlatform()
        app = make_action_app(PlatformActionHandler(plugin), adapter_id=ADAPTER_ID)
        async with TestClient(TestServer(app)) as c:
            body = await post(
                c, "message.send_image", {"chat_id": "1", "image": "https://x.example/a.png"}
            )
        assert body["ok"] is False
        assert "send_media" in body["error"] or "出站媒体" in body["error"]
        assert "降级" in body["error"], "必须告诉插件该怎么降级"

    async def test_unknown_action_lists_available(self, bare_client):
        body = await post(bare_client, "qq.send_like", {"user_id": "1", "times": 1})
        assert body["ok"] is False
        assert "qq.send_like" in body["error"]
        assert "message.send_text" in body["error"], "要列出这个平台实际能做什么"

    async def test_platform_scoped_action_on_wrong_platform(self):
        """TG 适配器收到 ``qq.*`` 必须是「不支持」，不能翻译成某个 TG 方法。"""
        plugin = RecordingPlatform(name="telegram")
        app = make_action_app(PlatformActionHandler(plugin), adapter_id=ADAPTER_ID)
        async with TestClient(TestServer(app)) as c:
            body = await post(c, "qq.send_like", {"user_id": "1", "times": 1})
        assert body["ok"] is False
        assert plugin.calls == [], "不该把 QQ 的动作发给 Telegram"


# --------------------------------------------------------------------------- #
# 健康检查：上报的动作表必须与真实能跑的一致
# --------------------------------------------------------------------------- #


class TestHealthListsRealActions:
    async def test_health_lists_media_and_native_actions(self, qq_client):
        resp = await qq_client.get("/v1/adapter/health")
        body = await resp.json()
        actions = set(body["actions"])
        # 通用两个 + 媒体两个 + QQ 九个
        assert {"message.send_text", "session.context"} <= actions
        assert {"message.send_image", "message.send_file"} <= actions
        assert set(QQ_ACTIONS) <= actions

    async def test_bare_platform_claims_only_generic(self, bare_client):
        resp = await bare_client.get("/v1/adapter/health")
        body = await resp.json()
        assert set(body["actions"]) == {"message.send_text", "session.context"}


def _sample(action: str, keys: tuple[str, ...]) -> dict[str, Any]:
    """按 ``ACTION_PARAMS`` 造一份合法参数。

    特殊值只影响「形状对不对」：``commands`` 要是对象数组、``options`` 要是
    字符串数组、``emoji`` 允许空串（那个动作的语义就是「撤销」）。
    """
    out: dict[str, Any] = {}
    for key in keys:
        if key == "commands":
            out[key] = [{"command": "start", "description": "开始"}]
        elif key == "options":
            out[key] = ["甲", "乙"]
        elif key in ("times", "message_id", "status", "ext_status"):
            out[key] = 1
        else:
            out[key] = f"v-{key}"
    return out
