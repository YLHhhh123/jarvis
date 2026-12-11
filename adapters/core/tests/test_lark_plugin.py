"""飞书/Lark 插件（``jarvis_adapter/builtin/lark/``）测试。

四层，与四个模块一一对应：

1. **``crypto``**：签名、解密、填充、IV 位置、Key 推导。重点是那三个**和
   企业微信相反**的细节（IV 前置 / 16 字节块 / Key = SHA256(EncryptKey)），
   它们才是真正会写错的地方。
2. **``api``**：token 缓存、失效重试、限流退避、网络错误。用本地 aiohttp
   mock server 真跑 HTTP 往返（patch 掉 session 会掩盖 URL/参数位置这类错误）。
3. **``convert``**：事件 → IncomingMessage 的全部边界，含"content 是 JSON
   字符串"和"sender_type=app 必须丢"这两条最容易踩的。
4. **``adapter``**：回调服务（URL 验证挑战 / 事件推送 / 验签 / 去重）、
   ``send``、``stop`` 幂等。用 ``port=0``，**不占固定端口**。

为什么 URL 验证挑战单独占一大段
------------------------------
飞书后台点「保存」时先发一次 ``{"type":"url_verification","challenge":...}``，
必须原样返回 ``challenge``。漏了这一步，**后台配置根本存不下去**，而飞书只
显示「请求地址校验失败」——这是整个插件里最容易漏、后果最致命的一条，
所以它既有纯函数测试，也有真跑一次 HTTP 的端到端测试。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
from typing import Any

import pytest
from aiohttp import web

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.errors import AdapterError
from jarvis_adapter.manager import PluginManager, read_manifest
from jarvis_adapter.message import IncomingMessage, OutgoingMessage

from jarvis_adapter.builtin.lark.adapter import DEFAULT_PATH, LarkAdapter
from jarvis_adapter.builtin.lark.api import (
    TOKEN_TTL_SECONDS,
    LarkApi,
    LarkApiError,
    LarkRateLimited,
    TokenError,
)
from jarvis_adapter.builtin.lark.convert import (
    MESSAGE_EVENT,
    LarkEventError,
    event_id_of,
    event_to_message,
    event_type_of,
    extract_text,
    is_url_verification,
    parse_content,
)
from jarvis_adapter.builtin.lark.crypto import (
    BLOCK_SIZE,
    CryptoError,
    DecryptError,
    IV_BYTES,
    LarkCrypto,
    SignatureError,
    compute_signature,
)

# --------------------------------------------------------------------------- #
# 常量（全部是占位符，不含任何真实凭据）
# --------------------------------------------------------------------------- #

APP_ID = "cli_PLACEHOLDER0001"
APP_SECRET = "PLACEHOLDER"
ENCRYPT_KEY = "PLACEHOLDER_ENCRYPT_KEY_0123456789"
VERIFY_TOKEN = "PLACEHOLDER_VERIFY_TOKEN"
BOT_OPEN_ID = "ou_PLACEHOLDER_BOT"
USER_OPEN_ID = "ou_PLACEHOLDER_USER"
OTHER_OPEN_ID = "ou_PLACEHOLDER_OTHER"
CHAT_ID = "oc_PLACEHOLDER_CHAT"
GROUP_CHAT_ID = "oc_PLACEHOLDER_GROUP"
MESSAGE_ID = "om_PLACEHOLDER_MSG"


# --------------------------------------------------------------------------- #
# 报文构造工具
# --------------------------------------------------------------------------- #


def build_message_event(
    text: str = "你好",
    *,
    message_type: str = "text",
    content: Any = None,
    chat_id: str = CHAT_ID,
    chat_type: str = "p2p",
    user_id: str = USER_OPEN_ID,
    sender_type: str = "user",
    message_id: str = MESSAGE_ID,
    event_id: str = "ev_PLACEHOLDER_1",
    create_time: str = "1700000000000",
    mentions: list[dict[str, Any]] | None = None,
    parent_id: str = "",
    token: str = VERIFY_TOKEN,
) -> dict[str, Any]:
    """造一条 ``im.message.receive_v1`` 事件体（和飞书真实推送同形）。

    ``content`` 默认按飞书的做法序列化成**字符串**——这正是要测的那个坑。
    """
    if content is None:
        content = json.dumps({"text": text}, ensure_ascii=False)
    message: dict[str, Any] = {
        "message_id": message_id,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "message_type": message_type,
        "content": content,
        "create_time": create_time,
    }
    if mentions is not None:
        message["mentions"] = mentions
    if parent_id:
        message["parent_id"] = parent_id
    return {
        "schema": "2.0",
        "header": {
            "event_id": event_id,
            "event_type": MESSAGE_EVENT,
            "create_time": create_time,
            "token": token,
            "app_id": APP_ID,
            "tenant_key": "PLACEHOLDER_TENANT",
        },
        "event": {
            "sender": {
                "sender_id": {
                    "open_id": user_id,
                    "union_id": "on_PLACEHOLDER",
                    "user_id": "PLACEHOLDER_UID",
                },
                "sender_type": sender_type,
                "tenant_key": "PLACEHOLDER_TENANT",
            },
            "message": message,
        },
    }


def convert(
    payload: dict[str, Any],
    *,
    prefix: str = "/",
    bot_open_id: str = BOT_OPEN_ID,
) -> IncomingMessage | None:
    return event_to_message(
        payload, command_prefix=prefix, bot_open_id=bot_open_id
    )


def make_crypto(encrypt_key: str = ENCRYPT_KEY, token: str = VERIFY_TOKEN) -> LarkCrypto:
    return LarkCrypto(encrypt_key=encrypt_key, verification_token=token)


def encrypted_body(
    payload: dict[str, Any],
    crypto: LarkCrypto,
    *,
    timestamp: str = "1700000000",
    nonce: str = "nonce-abc",
) -> tuple[str, dict[str, str]]:
    """把事件体加密成飞书的样子，返回 ``(raw_body, headers)``。

    注意：飞书加密的是**整个事件体 JSON 字符串**，外面再包一层
    ``{"encrypt": "..."}``。签名算的是外层这个 body。
    """
    plain = json.dumps(payload, ensure_ascii=False)
    encrypt = crypto.encrypt(plain)
    body = json.dumps({"encrypt": encrypt})
    signature = compute_signature(
        crypto.encrypt_key, timestamp, nonce, body
    )
    headers = {
        "X-Lark-Signature": signature,
        "X-Lark-Request-Timestamp": timestamp,
        "X-Lark-Request-Nonce": nonce,
        "Content-Type": "application/json",
    }
    return body, headers


# =========================================================================== #
# 1. crypto —— 签名
# =========================================================================== #


def test_signature_matches_manual_sha256() -> None:
    """1. 签名 = sha256(timestamp + nonce + key + body)，可独立复算。"""
    body = '{"encrypt":"abc"}'
    expected = hashlib.sha256(
        f"1700000000nonce-abc{ENCRYPT_KEY}{body}".encode("utf-8")
    ).hexdigest()
    assert compute_signature(ENCRYPT_KEY, "1700000000", "nonce-abc", body) == expected


def test_signature_is_not_sorted_concatenation() -> None:
    """1b. **关键**：飞书是直接拼接，不是企微那种"排序后拼接"。

    两者算出的值一定不同。照抄企微的 ``sorted()`` 会永远验不过，
    而错误现象只是"签名失败"，看不出根因。
    """
    body = "B"
    direct = compute_signature("KEY", "TS", "NONCE", body)
    sorted_concat = hashlib.sha256(
        "".join(sorted(["KEY", "TS", "NONCE", body])).encode("utf-8")
    ).hexdigest()
    assert direct != sorted_concat


def test_verify_signature_accepts_correct() -> None:
    """2. 正确签名通过。"""
    crypto = make_crypto()
    body = '{"encrypt":"x"}'
    sig = compute_signature(ENCRYPT_KEY, "1", "2", body)
    crypto.verify_signature(sig, "1", "2", body)  # 不抛就是通过


def test_verify_signature_accepts_uppercase() -> None:
    crypto = make_crypto()
    body = "{}"
    sig = compute_signature(ENCRYPT_KEY, "1", "2", body).upper()
    crypto.verify_signature(sig, "1", "2", body)


def test_verify_signature_rejects_wrong_body() -> None:
    """3. body 被改 → 拒绝。"""
    crypto = make_crypto()
    sig = compute_signature(ENCRYPT_KEY, "1", "2", '{"a":1}')
    with pytest.raises(SignatureError):
        crypto.verify_signature(sig, "1", "2", '{"a":2}')


def test_verify_signature_rejects_wrong_key() -> None:
    crypto = make_crypto()
    body = "{}"
    sig = compute_signature("别的KEY", "1", "2", body)
    with pytest.raises(SignatureError):
        crypto.verify_signature(sig, "1", "2", body)


def test_verify_signature_rejects_missing_header() -> None:
    crypto = make_crypto()
    with pytest.raises(SignatureError, match="X-Lark-Signature"):
        crypto.verify_signature("", "1", "2", "{}")


def test_signature_rejected_when_encryption_disabled() -> None:
    """没配 Encrypt Key 时验签是**配置错误**，不能静默放行。"""
    crypto = make_crypto(encrypt_key="")
    assert crypto.enabled is False
    with pytest.raises(CryptoError):
        crypto.verify_signature("abc", "1", "2", "{}")


# =========================================================================== #
# 2. crypto —— Verification Token
# =========================================================================== #


def test_verify_token_accepts_correct() -> None:
    make_crypto().verify_token(VERIFY_TOKEN)


def test_verify_token_rejects_wrong() -> None:
    with pytest.raises(SignatureError):
        make_crypto().verify_token("wrong")


def test_verify_token_rejects_missing_when_configured() -> None:
    with pytest.raises(SignatureError, match="header.token"):
        make_crypto().verify_token("")


def test_verify_token_skipped_when_not_configured() -> None:
    """没配 token 时跳过校验（这是合法的可选配置，不是漏洞）。"""
    make_crypto(token="").verify_token("随便什么")


# =========================================================================== #
# 3. crypto —— 加解密（三个和企微相反的细节）
# =========================================================================== #


def test_key_is_sha256_of_encrypt_key() -> None:
    """4. **关键**：AES Key = SHA256(Encrypt Key)，不是补齐/截断。"""
    crypto = make_crypto()
    assert crypto._key == hashlib.sha256(ENCRYPT_KEY.encode("utf-8")).digest()
    assert len(crypto._key) == 32


def test_iv_is_prefixed_to_ciphertext() -> None:
    """5. **关键**：IV 是随机的，且明文拼在密文**前面**。

    企微的 IV 是"密钥前 16 字节"且不传输。照抄企微会解不出来。
    """
    crypto = make_crypto()
    blob = base64.b64decode(crypto.encrypt("hello"))
    assert len(blob) > IV_BYTES
    # IV 段不可能是全 0（os.urandom 的概率可忽略）
    assert blob[:IV_BYTES] != b"\x00" * IV_BYTES
    # 两次加密的 IV 不同 → 说明是随机 IV 而不是密钥前缀
    blob2 = base64.b64decode(crypto.encrypt("hello"))
    assert blob[:IV_BYTES] != blob2[:IV_BYTES]


def test_padding_block_is_16_not_32() -> None:
    """6. **关键**：PKCS#7 块大小是 16（企微是 32）。"""
    assert BLOCK_SIZE == 16
    crypto = make_crypto()
    # 15 字节明文 → 补 1 字节 → 16 字节密文 + 16 字节 IV
    blob = base64.b64decode(crypto.encrypt("a" * 15))
    assert len(blob) == IV_BYTES + 16
    # 16 字节明文 → 补满一整块 → 32 字节密文
    blob = base64.b64decode(crypto.encrypt("a" * 16))
    assert len(blob) == IV_BYTES + 32


def test_roundtrip_encrypt_decrypt() -> None:
    crypto = make_crypto()
    plain = '{"text":"你好，世界 🌏"}'
    assert crypto.decrypt(crypto.encrypt(plain)) == plain


def test_decrypt_rejects_bad_base64() -> None:
    with pytest.raises(DecryptError, match="Base64"):
        make_crypto().decrypt("!!!not base64!!!")


def test_decrypt_rejects_empty() -> None:
    with pytest.raises(DecryptError):
        make_crypto().decrypt("")


def test_decrypt_rejects_too_short_for_iv() -> None:
    with pytest.raises(DecryptError, match="IV"):
        make_crypto().decrypt(base64.b64encode(b"short").decode())


def test_decrypt_rejects_non_block_aligned() -> None:
    blob = os.urandom(IV_BYTES + 7)
    with pytest.raises(DecryptError, match="整数倍"):
        make_crypto().decrypt(base64.b64encode(blob).decode())


def test_decrypt_rejects_wrong_key() -> None:
    """密钥不对 → 填充校验失败（而不是返回乱码）。"""
    blob = make_crypto(encrypt_key="KEY-A").encrypt("hello world")
    with pytest.raises(DecryptError):
        make_crypto(encrypt_key="KEY-B").decrypt(blob)


def test_decrypt_rejects_bad_padding_bytes() -> None:
    """填充内容必须每个字节都等于填充长度，不能只信最后一个字节。"""
    crypto = make_crypto()
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    iv = os.urandom(IV_BYTES)
    # 手工造一个"最后一字节是 4，但前 3 个不是 4"的**完整 16 字节块**
    # （不足一块时 CBC encryptor 会在 finalize 抛错，测不到填充校验）
    bad = b"A" * 12 + b"\x01\x01\x01\x04"
    assert len(bad) == BLOCK_SIZE
    enc = Cipher(algorithms.AES(crypto._key), modes.CBC(iv)).encryptor()
    ct = enc.update(bad) + enc.finalize()
    with pytest.raises(DecryptError, match="填充"):
        crypto.decrypt(base64.b64encode(iv + ct).decode())


def test_decode_body_plain_json_when_no_encrypt() -> None:
    """没开加密时 body 就是明文事件体，直接返回。"""
    payload = build_message_event()
    assert make_crypto().decode_body(json.dumps(payload)) == payload


def test_decode_body_decrypts_encrypt_wrapper() -> None:
    """开了加密时 body 是 ``{"encrypt": "..."}``，要解出内层事件体。"""
    crypto = make_crypto()
    payload = build_message_event()
    body, _ = encrypted_body(payload, crypto)
    assert crypto.decode_body(body) == payload


def test_decode_body_rejects_non_json() -> None:
    from jarvis_adapter.builtin.lark.crypto import BodyError

    with pytest.raises(BodyError):
        make_crypto().decode_body("这不是 json")


def test_decode_body_rejects_empty() -> None:
    from jarvis_adapter.builtin.lark.crypto import BodyError

    with pytest.raises(BodyError):
        make_crypto().decode_body("")


# =========================================================================== #
# 4. convert —— content 是 JSON 字符串
# =========================================================================== #


def test_parse_content_from_json_string() -> None:
    """7. **关键**：content 是 JSON **字符串**，必须二次 parse。"""
    assert parse_content('{"text":"你好"}') == {"text": "你好"}


def test_parse_content_tolerates_object() -> None:
    assert parse_content({"text": "x"}) == {"text": "x"}


def test_parse_content_rejects_bad_json() -> None:
    with pytest.raises(LarkEventError):
        parse_content("{不是 json")


def test_parse_content_rejects_non_object_json() -> None:
    with pytest.raises(LarkEventError, match="对象"):
        parse_content("[1,2,3]")


# =========================================================================== #
# 5. convert —— 消息转换
# =========================================================================== #


def test_text_message_converts() -> None:
    """8. text 消息 → IncomingMessage（私聊）。"""
    msg = convert(build_message_event("在吗"))
    assert msg is not None
    assert msg.platform == "lark"
    assert msg.text == "在吗"
    assert msg.is_group is False
    assert msg.channel_id == CHAT_ID
    assert msg.user_id == USER_OPEN_ID
    assert msg.message_id == MESSAGE_ID
    assert msg.timestamp_ms == 1700000000000


def test_text_with_empty_content_returns_none() -> None:
    """空正文进 Router 只会被判 EMPTY，早点挡掉。"""
    assert convert(build_message_event(content='{"text":""}')) is None
    assert convert(build_message_event(content='{"text":"   "}')) is None


def test_group_chat_is_group() -> None:
    """9. chat_type=group → is_group=True。"""
    msg = convert(
        build_message_event("大家好", chat_type="group", chat_id=GROUP_CHAT_ID)
    )
    assert msg is not None
    assert msg.is_group is True
    assert msg.channel_id == GROUP_CHAT_ID


def test_app_sender_is_dropped() -> None:
    """10. **最关键**：sender_type=app → None。防 bot 自问自答死循环。"""
    assert convert(build_message_event("我是 bot", sender_type="app")) is None


def test_missing_open_id_returns_none() -> None:
    payload = build_message_event()
    payload["event"]["sender"]["sender_id"].pop("open_id")
    assert convert(payload) is None


def test_missing_chat_id_returns_none() -> None:
    payload = build_message_event()
    payload["event"]["message"].pop("chat_id")
    assert convert(payload) is None


def test_missing_event_returns_none() -> None:
    payload = build_message_event()
    payload.pop("event")
    assert convert(payload) is None


# =========================================================================== #
# 6. convert —— 富文本 post
# =========================================================================== #


def test_post_message_flattens_paragraphs() -> None:
    """11. post 富文本 → 按段落拼成纯文本。"""
    post = {
        "title": "标题",
        "content": [
            [{"tag": "text", "text": "第一段"}],
            [{"tag": "text", "text": "第二段"}],
        ],
    }
    msg = convert(
        build_message_event(
            message_type="post", content=json.dumps(post, ensure_ascii=False)
        )
    )
    assert msg is not None
    assert msg.text == "标题\n第一段\n第二段"


def test_post_restores_at_and_link() -> None:
    """11b. @ 还原成人名，链接保留可见文字（href 对模型没意义）。"""
    post = {
        "content": [
            [
                {"tag": "at", "user_id": OTHER_OPEN_ID, "user_name": "张三"},
                {"tag": "text", "text": " 看这个 "},
                {"tag": "a", "text": "官网", "href": "https://example.com/very/long"},
            ]
        ]
    }
    msg = convert(
        build_message_event(
            message_type="post", content=json.dumps(post, ensure_ascii=False)
        )
    )
    assert msg is not None
    assert msg.text == "@张三 看这个 官网"


def test_post_with_locale_wrapper() -> None:
    """少数 payload 带语言外壳（zh_cn），要能剥开。"""
    post = {"zh_cn": {"content": [[{"tag": "text", "text": "内容"}]]}}
    msg = convert(
        build_message_event(
            message_type="post", content=json.dumps(post, ensure_ascii=False)
        )
    )
    assert msg is not None
    assert msg.text == "内容"


def test_post_empty_returns_none() -> None:
    post = {"content": [[{"tag": "text", "text": "  "}]]}
    assert (
        convert(
            build_message_event(
                message_type="post", content=json.dumps(post, ensure_ascii=False)
            )
        )
        is None
    )


# =========================================================================== #
# 7. convert —— 媒体占位符
# =========================================================================== #


@pytest.mark.parametrize(
    "message_type,expected",
    [
        ("image", "[图片]"),
        ("audio", "[语音]"),
        ("media", "[视频]"),
        ("sticker", "[表情]"),
        ("interactive", "[卡片]"),
        ("share_chat", "[名片]"),
    ],
)
def test_media_placeholders(message_type: str, expected: str) -> None:
    """12. 非文本消息 → 占位符（让模型知道"这里有个东西"）。"""
    msg = convert(build_message_event(message_type=message_type, content="{}"))
    assert msg is not None
    assert msg.text == expected


def test_file_message_keeps_name() -> None:
    msg = convert(
        build_message_event(
            message_type="file",
            content=json.dumps({"file_key": "file_x", "file_name": "报告.pdf"}),
        )
    )
    assert msg is not None
    assert msg.text == "[文件: 报告.pdf]"


def test_file_message_without_name() -> None:
    msg = convert(build_message_event(message_type="file", content="{}"))
    assert msg is not None
    assert msg.text == "[文件]"


def test_unknown_message_type_becomes_bracket() -> None:
    msg = convert(build_message_event(message_type="weird", content="{}"))
    assert msg is not None
    assert msg.text == "[weird]"


def test_extract_text_unknown_type() -> None:
    assert extract_text("nope", {}) == "[nope]"


# =========================================================================== #
# 8. convert —— @ / 指令 / 引用 / 时间戳
# =========================================================================== #


def test_mentions_me_in_group() -> None:
    """13. 群里 @ 我 → mentions_me=True，且正文占位符还原成人名。"""
    mentions = [
        {"key": "@_user_1", "id": {"open_id": BOT_OPEN_ID}, "name": "小助手"},
    ]
    msg = convert(
        build_message_event(
            "@_user_1 在吗",
            chat_type="group",
            chat_id=GROUP_CHAT_ID,
            mentions=mentions,
        )
    )
    assert msg is not None
    assert msg.mentions_me is True
    assert msg.text == "@小助手 在吗"


def test_mention_other_is_not_me() -> None:
    mentions = [{"key": "@_user_1", "id": {"open_id": OTHER_OPEN_ID}, "name": "张三"}]
    msg = convert(
        build_message_event(
            "@_user_1 你好", chat_type="group", chat_id=GROUP_CHAT_ID, mentions=mentions
        )
    )
    assert msg is not None
    assert msg.mentions_me is False


def test_mentions_me_false_without_bot_open_id() -> None:
    """没配 bot_open_id 就认不出"我"——这是配置缺失，不是 bug。"""
    mentions = [{"key": "@_user_1", "id": {"open_id": BOT_OPEN_ID}, "name": "bot"}]
    msg = convert(
        build_message_event(
            "@_user_1 hi", chat_type="group", chat_id=GROUP_CHAT_ID, mentions=mentions
        ),
        bot_open_id="",
    )
    assert msg is not None
    assert msg.mentions_me is False


def test_mentions_me_false_in_p2p() -> None:
    """私聊恒 False（Router 对私聊直接回，不依赖点名）。"""
    mentions = [{"key": "@_user_1", "id": {"open_id": BOT_OPEN_ID}, "name": "bot"}]
    msg = convert(build_message_event("@_user_1 hi", mentions=mentions))
    assert msg is not None
    assert msg.mentions_me is False


def test_command_prefix_detected_and_stripped() -> None:
    """14. ``/help`` → is_command，前缀剥掉。"""
    msg = convert(build_message_event("/help"))
    assert msg is not None
    assert msg.is_command is True
    assert msg.text == "help"


def test_command_prefix_empty_disables() -> None:
    msg = convert(build_message_event("/help"), prefix="")
    assert msg is not None
    assert msg.is_command is False
    assert msg.text == "/help"


def test_prefix_not_at_start_is_not_command() -> None:
    msg = convert(build_message_event("请看 /help"))
    assert msg is not None
    assert msg.is_command is False


def test_prefix_only_returns_none() -> None:
    assert convert(build_message_event("/")) is None


def test_parent_id_becomes_reply_to() -> None:
    """15. ``parent_id`` → ``reply_to_id``（引用回复）。"""
    msg = convert(build_message_event("回复你", parent_id="om_PREV"))
    assert msg is not None
    assert msg.reply_to_id == "om_PREV"


def test_root_id_fallback_for_reply() -> None:
    payload = build_message_event("x")
    payload["event"]["message"]["root_id"] = "om_ROOT"
    msg = convert(payload)
    assert msg is not None
    assert msg.reply_to_id == "om_ROOT"


def test_timestamp_already_millis() -> None:
    """create_time 本身就是毫秒，不再乘 1000。"""
    msg = convert(build_message_event(create_time="1700000000123"))
    assert msg is not None
    assert msg.timestamp_ms == 1700000000123


def test_timestamp_invalid_is_zero() -> None:
    msg = convert(build_message_event(create_time="不是时间"))
    assert msg is not None
    assert msg.timestamp_ms == 0


def test_raw_preserved() -> None:
    payload = build_message_event()
    msg = convert(payload)
    assert msg is not None
    assert msg.raw is payload


def test_bad_event_returns_none_not_raise() -> None:
    """畸形事件不能抛异常把回调服务带崩。"""
    assert event_to_message({"event": "不是对象"}) is None
    assert event_to_message({"event": {"sender": {}, "message": {}}}) is None


# =========================================================================== #
# 9. convert —— 信封辅助函数
# =========================================================================== #


def test_is_url_verification() -> None:
    assert is_url_verification({"type": "url_verification"}) is True
    assert is_url_verification({"schema": "2.0", "header": {}}) is False


def test_event_type_and_id_extraction() -> None:
    payload = build_message_event(event_id="ev_1")
    assert event_type_of(payload) == MESSAGE_EVENT
    assert event_id_of(payload) == "ev_1"


def test_event_type_falls_back_to_legacy_layout() -> None:
    """schema 1.0 把 type 放在 event 里，也要认。"""
    assert event_type_of({"event": {"type": "im.message.receive_v1"}}) == MESSAGE_EVENT


# =========================================================================== #
# 10. api —— 本地假飞书（真跑 HTTP 往返）
# =========================================================================== #


class MockLark:
    """飞书 Open API 的本地桩。

    为什么真起一个 HTTP 服务而不是 patch ``aiohttp.ClientSession``：
    patch 会掩盖"URL 拼错""参数放 query 还是 body""content 是不是字符串"
    这三类错误，而它们恰好是最容易写错的地方。

    用 ``127.0.0.1:0`` 让内核分配端口，**不占固定端口**。
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        #: path → 依次返回的 payload 列表（用完后重复最后一个）
        self.script: dict[str, list[dict[str, Any]]] = {}
        self.status = 200
        self.raw_body: str | None = None
        self._runner: web.AppRunner | None = None
        self.base_url = ""

    async def __aenter__(self) -> "MockLark":
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def on(self, path: str, *payloads: dict[str, Any]) -> None:
        self.script[path] = list(payloads)

    def count(self, path: str) -> int:
        return sum(1 for c in self.calls if c["path"] == path)

    async def _handle(self, request: web.Request) -> web.Response:
        path = "/" + request.match_info["tail"]
        body = await request.text()
        entry: dict[str, Any] = {
            "method": request.method,
            "path": path,
            "query": dict(request.query),
            "body": body,
            "json": None,
            "headers": dict(request.headers),
        }
        self.calls.append(entry)
        if body:
            try:
                entry["json"] = json.loads(body)
            except ValueError:
                pass

        if self.raw_body is not None:
            return web.Response(text=self.raw_body, status=self.status)
        queue = self.script.get(path) or [{"code": 0, "msg": "ok"}]
        payload = queue[0] if len(queue) == 1 else queue.pop(0)
        return web.json_response(payload, status=self.status)


@pytest.fixture
async def mock_lark():
    async with MockLark() as server:
        yield server


TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
SEND_PATH = "/open-apis/im/v1/messages"


def make_api(mock: MockLark, **overrides: Any) -> LarkApi:
    kwargs: dict[str, Any] = {
        "app_id": APP_ID,
        "app_secret": APP_SECRET,
        "base_url": mock.base_url,
    }
    kwargs.update(overrides)
    return LarkApi(**kwargs)


async def test_token_fetched_once_and_cached(mock_lark: MockLark) -> None:
    """16. **关键**：两次调用只换一次 token（飞书限流 100 次/分钟）。"""
    mock_lark.on(
        TOKEN_PATH,
        {"code": 0, "msg": "ok", "tenant_access_token": "T-1", "expire": 7200},
    )
    api = make_api(mock_lark)
    try:
        assert await api.get_token() == "T-1"
        assert await api.get_token() == "T-1"
    finally:
        await api.close()

    assert api.token_fetches == 1
    assert mock_lark.count(TOKEN_PATH) == 1


async def test_token_uses_post_body_not_query(mock_lark: MockLark) -> None:
    """17. app_id/app_secret 走 **body**（飞书这个接口不收 query）。"""
    mock_lark.on(TOKEN_PATH, {"code": 0, "tenant_access_token": "T", "expire": 7200})
    api = make_api(mock_lark)
    try:
        await api.get_token()
    finally:
        await api.close()

    call = mock_lark.calls[-1]
    assert call["method"] == "POST"
    assert call["json"] == {"app_id": APP_ID, "app_secret": APP_SECRET}


async def test_token_refreshes_after_expiry(mock_lark: MockLark) -> None:
    """18. 过期后（扣掉 300s 提前量）会重新拉。"""
    mock_lark.on(
        TOKEN_PATH,
        {"code": 0, "tenant_access_token": "T-1", "expire": 7200},
        {"code": 0, "tenant_access_token": "T-2", "expire": 7200},
    )
    now = [1000.0]
    api = make_api(mock_lark, clock=lambda: now[0])
    try:
        assert await api.get_token() == "T-1"
        # 6900 秒后仍在缓存内（7200 - 300）
        now[0] += 6899
        assert await api.get_token() == "T-1"
        # 越过提前量 → 刷新
        now[0] += 2
        assert await api.get_token() == "T-2"
    finally:
        await api.close()

    assert api.token_fetches == 2
    assert mock_lark.count(TOKEN_PATH) == 2


async def test_token_margin_never_eats_whole_ttl(mock_lark: MockLark) -> None:
    """19. 飞书若返回很小的 expire（异常值），提前量不能吃掉整个有效期。

    否则会变成"每次调用都刷新"，把 100 次/分钟的额度烧光。
    """
    mock_lark.on(
        TOKEN_PATH,
        {"code": 0, "tenant_access_token": "T-1", "expire": 200},
        {"code": 0, "tenant_access_token": "T-2", "expire": 200},
    )
    now = [0.0]
    api = make_api(mock_lark, clock=lambda: now[0])
    try:
        await api.get_token()
        # 只走了 99 秒（200 // 2 = 100 的提前量 → 100 秒后过期），不该刷新
        now[0] += 99
        assert await api.get_token() == "T-1"
    finally:
        await api.close()

    assert api.token_fetches == 1


async def test_token_failure_raises_token_error(mock_lark: MockLark) -> None:
    mock_lark.on(TOKEN_PATH, {"code": 10003, "msg": "invalid app_id"})
    api = make_api(mock_lark)
    try:
        with pytest.raises(TokenError) as excinfo:
            await api.get_token()
    finally:
        await api.close()
    assert excinfo.value.code == 10003


async def test_concurrent_token_requests_fetch_once(mock_lark: MockLark) -> None:
    """20. 并发 10 个请求只打一次 token 接口（``asyncio.Lock`` 串行化）。"""
    mock_lark.on(TOKEN_PATH, {"code": 0, "tenant_access_token": "T", "expire": 7200})
    api = make_api(mock_lark)
    try:
        results = await asyncio.gather(*[api.get_token() for _ in range(10)])
    finally:
        await api.close()

    assert set(results) == {"T"}
    assert api.token_fetches == 1
    assert mock_lark.count(TOKEN_PATH) == 1


async def test_send_text_posts_expected_body(mock_lark: MockLark) -> None:
    """21. 发消息：路径、query、header、content 是**字符串**。"""
    mock_lark.on(TOKEN_PATH, {"code": 0, "tenant_access_token": "T", "expire": 7200})
    mock_lark.on(SEND_PATH, {"code": 0, "msg": "ok", "data": {"message_id": "om-1"}})
    api = make_api(mock_lark)
    try:
        result = await api.send_text(CHAT_ID, "你好")
    finally:
        await api.close()

    assert result["data"]["message_id"] == "om-1"
    call = mock_lark.calls[-1]
    assert call["path"] == SEND_PATH
    assert call["query"]["receive_id_type"] == "chat_id"
    assert call["headers"]["Authorization"] == "Bearer T"
    assert call["json"]["receive_id"] == CHAT_ID
    assert call["json"]["msg_type"] == "text"
    # **content 必须是字符串**（对象会被飞书拒掉）
    assert isinstance(call["json"]["content"], str)
    assert json.loads(call["json"]["content"]) == {"text": "你好"}


async def test_send_text_with_reply(mock_lark: MockLark) -> None:
    mock_lark.on(TOKEN_PATH, {"code": 0, "tenant_access_token": "T", "expire": 7200})
    api = make_api(mock_lark)
    try:
        await api.send_text(CHAT_ID, "回复", reply_to="om-PREV")
    finally:
        await api.close()
    assert mock_lark.calls[-1]["json"]["reply_message_id"] == "om-PREV"


async def test_send_text_rejects_empty_content(mock_lark: MockLark) -> None:
    """飞书对空文本报 230001，错误信息看不出是"内容为空"，提前挡住。"""
    api = make_api(mock_lark)
    try:
        with pytest.raises(LarkApiError, match="为空"):
            await api.send_text(CHAT_ID, "   ")
    finally:
        await api.close()


async def test_send_text_retries_once_on_token_invalid(mock_lark: MockLark) -> None:
    """22. token 失效 → 强制刷新后重试一次。"""
    mock_lark.on(
        TOKEN_PATH,
        {"code": 0, "tenant_access_token": "T-OLD", "expire": 7200},
        {"code": 0, "tenant_access_token": "T-NEW", "expire": 7200},
    )
    mock_lark.on(
        SEND_PATH,
        {"code": 99991663, "msg": "Invalid access token"},
        {"code": 0, "msg": "ok", "data": {"message_id": "om-2"}},
    )
    api = make_api(mock_lark)
    try:
        result = await api.send_text(CHAT_ID, "hi")
    finally:
        await api.close()

    assert result["data"]["message_id"] == "om-2"
    assert api.token_fetches == 2
    assert mock_lark.count(SEND_PATH) == 2
    # 第二次用的是新 token
    assert mock_lark.calls[-1]["headers"]["Authorization"] == "Bearer T-NEW"


async def test_send_text_gives_up_after_second_token_error(mock_lark: MockLark) -> None:
    mock_lark.on(TOKEN_PATH, {"code": 0, "tenant_access_token": "T", "expire": 7200})
    mock_lark.on(SEND_PATH, {"code": 99991663, "msg": "Invalid access token"})
    api = make_api(mock_lark)
    try:
        with pytest.raises(LarkApiError, match="刷新 token 后仍返回"):
            await api.send_text(CHAT_ID, "hi")
    finally:
        await api.close()
    # 只重试一次，不能无限循环
    assert mock_lark.count(SEND_PATH) == 2


async def test_send_text_backs_off_on_rate_limit(mock_lark: MockLark) -> None:
    """23. 限流 → 退避后重试（用假 sleep，不真等）。"""
    mock_lark.on(TOKEN_PATH, {"code": 0, "tenant_access_token": "T", "expire": 7200})
    mock_lark.on(
        SEND_PATH,
        {"code": 99991400, "msg": "rate limited"},
        {"code": 0, "msg": "ok", "data": {"message_id": "om-3"}},
    )
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    api = make_api(mock_lark, sleep=fake_sleep)
    try:
        result = await api.send_text(CHAT_ID, "hi")
    finally:
        await api.close()

    assert result["data"]["message_id"] == "om-3"
    assert sleeps == [1.0]
    assert mock_lark.count(SEND_PATH) == 2


async def test_send_text_raises_rate_limited_when_exhausted(mock_lark: MockLark) -> None:
    mock_lark.on(TOKEN_PATH, {"code": 0, "tenant_access_token": "T", "expire": 7200})
    mock_lark.on(SEND_PATH, {"code": 99991400, "msg": "rate limited"})

    async def no_sleep(_seconds: float) -> None:
        return None

    api = make_api(mock_lark, sleep=no_sleep, max_rate_limit_retries=1)
    try:
        with pytest.raises(LarkRateLimited):
            await api.send_text(CHAT_ID, "hi")
    finally:
        await api.close()


async def test_other_error_code_raises_immediately(mock_lark: MockLark) -> None:
    mock_lark.on(TOKEN_PATH, {"code": 0, "tenant_access_token": "T", "expire": 7200})
    mock_lark.on(SEND_PATH, {"code": 230001, "msg": "invalid param"})
    api = make_api(mock_lark)
    try:
        with pytest.raises(LarkApiError) as excinfo:
            await api.send_text(CHAT_ID, "hi")
    finally:
        await api.close()
    assert excinfo.value.code == 230001
    assert mock_lark.count(SEND_PATH) == 1


async def test_network_error_raises_api_error() -> None:
    """连不上 → LarkApiError（带上下文，而不是裸的 ClientConnectorError）。

    "连不上"在不同环境里表现为 refused 或 timeout（代理、防火墙、Windows
    对未监听端口的不同处理），两种都算网络层失败，所以只断言"被包成了
    LarkApiError 且消息里有请求上下文"，不断言具体是哪一个。
    """
    api = LarkApi(
        app_id=APP_ID,
        app_secret=APP_SECRET,
        base_url="http://127.0.0.1:1",  # 必然连不上
        timeout_seconds=1.0,
    )
    try:
        with pytest.raises(LarkApiError) as excinfo:
            await api.get_token()
    finally:
        await api.close()
    assert "tenant_access_token" in str(excinfo.value)


async def test_non_json_response_raises(mock_lark: MockLark) -> None:
    mock_lark.status = 200
    mock_lark.raw_body = "<html>502 Bad Gateway</html>"
    api = make_api(mock_lark)
    try:
        with pytest.raises(LarkApiError):
            await api.get_token()
    finally:
        await api.close()


def test_api_rejects_empty_credentials() -> None:
    with pytest.raises(LarkApiError):
        LarkApi(app_id="", app_secret=APP_SECRET)
    with pytest.raises(LarkApiError):
        LarkApi(app_id=APP_ID, app_secret="")


def test_token_ttl_constant_is_7200() -> None:
    """飞书 tenant_access_token 有效期是 2 小时。"""
    assert TOKEN_TTL_SECONDS == 7200


# =========================================================================== #
# 11. adapter —— 回调服务
# =========================================================================== #

BASE_CONFIG: dict[str, Any] = {
    "app_id": APP_ID,
    "app_secret": APP_SECRET,
    "encrypt_key": ENCRYPT_KEY,
    "verification_token": VERIFY_TOKEN,
    # port=0：让内核分配端口，测试之间不会互相抢。
    "bind": "127.0.0.1",
    "port": 0,
    "path": DEFAULT_PATH,
    "bot_open_id": BOT_OPEN_ID,
    "base_url": "https://open.feishu.cn",
    "command_prefix": "/",
}


def make_ctx(config: dict[str, Any], emitted: list[IncomingMessage]) -> PluginContext:
    async def _emit(msg: IncomingMessage) -> None:
        emitted.append(msg)

    return PluginContext(
        config=config,
        logger=make_plugin_logger("lark"),
        emit=_emit,
        plugin_name="lark",
    )


def new_adapter(emitted: list[IncomingMessage], **cfg: Any) -> LarkAdapter:
    adapter = LarkAdapter()
    config = dict(BASE_CONFIG)
    config.update(cfg)
    adapter.attach(make_ctx(config, emitted))
    return adapter


def point_api_at(adapter: LarkAdapter, mock: MockLark) -> None:
    """把适配器内部的 api 指向 mock server。

    为什么不改 ``start()`` 签名：插件契约不允许给 ``start`` 加参数。
    这里直接替换私有字段，测试代码允许这么做（生产路径不碰）。
    """
    api = adapter._api
    assert api is not None
    api._base_url = mock.base_url


def callback_url(adapter: LarkAdapter) -> str:
    return f"http://127.0.0.1:{adapter._port}{adapter._path}"


async def post_event(
    adapter: LarkAdapter,
    body: str,
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    """按飞书的方式 POST 一条回调。"""
    return await _request("POST", callback_url(adapter), body=body, headers=headers)


async def _request(
    method: str,
    url: str,
    *,
    params: dict[str, str] | None = None,
    body: str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    """最小 HTTP 客户端，返回 ``(status, text)``。"""
    import aiohttp as _aiohttp

    async with _aiohttp.ClientSession() as session:
        async with session.request(
            method, url, params=params, data=body, headers=headers or {}
        ) as resp:
            return resp.status, await resp.text()


async def test_start_and_stop_lifecycle() -> None:
    """24. start 起 HTTP 服务；stop 后释放（幂等）。"""
    adapter = new_adapter([])
    await adapter.start()
    try:
        assert adapter._started is True
        assert adapter._port != 0
        status, text = await _request(
            "GET", f"http://127.0.0.1:{adapter._port}/healthz"
        )
        assert status == 200
        assert json.loads(text)["plugin"] == "lark"
    finally:
        await adapter.stop()

    assert adapter._started is False
    # 再停两次不应抛异常
    await adapter.stop()
    await adapter.stop()


async def test_start_is_idempotent() -> None:
    adapter = new_adapter([])
    await adapter.start()
    try:
        first_port = adapter._port
        await adapter.start()
        assert adapter._port == first_port
    finally:
        await adapter.stop()


async def test_start_requires_credentials() -> None:
    adapter = new_adapter([], app_id="")
    with pytest.raises(AdapterError, match="app_id"):
        await adapter.start()


# --------------------------------------------------------------------------- #
# URL 验证挑战 —— 最容易漏、也最致命的一条
# --------------------------------------------------------------------------- #


async def test_url_verification_returns_challenge_plaintext() -> None:
    """25. **最关键**：URL 验证挑战必须原样返回 challenge。

    漏了这一步，飞书后台配置**根本存不下去**，而它只显示"请求地址校验失败"。

    这里用「未配 Encrypt Key」的部署形态：飞书此时发明文、不带签名头
    （配了 Encrypt Key 的形态见下一个用例，那条是签名 + 加密的）。
    """
    adapter = new_adapter([], encrypt_key="")
    await adapter.start()
    try:
        challenge = "ajls384kdjx98XX"
        body = json.dumps(
            {"type": "url_verification", "challenge": challenge, "token": VERIFY_TOKEN}
        )
        status, text = await post_event(adapter, body)
    finally:
        await adapter.stop()

    assert status == 200
    payload = json.loads(text)
    assert payload == {"challenge": challenge}


async def test_url_verification_works_when_encrypted() -> None:
    """25b. 开了加密时，URL 验证请求也可能被包在 ``{"encrypt": ...}`` 里。"""
    adapter = new_adapter([])
    await adapter.start()
    try:
        crypto = make_crypto()
        inner = json.dumps(
            {"type": "url_verification", "challenge": "CH-1", "token": VERIFY_TOKEN}
        )
        body = json.dumps({"encrypt": crypto.encrypt(inner)})
        headers = {
            "X-Lark-Signature": compute_signature(
                crypto.encrypt_key, "1", "2", body
            ),
            "X-Lark-Request-Timestamp": "1",
            "X-Lark-Request-Nonce": "2",
        }
        status, text = await post_event(adapter, body, headers)
    finally:
        await adapter.stop()

    assert status == 200
    assert json.loads(text) == {"challenge": "CH-1"}


async def test_url_verification_missing_challenge_is_400() -> None:
    adapter = new_adapter([], encrypt_key="")
    await adapter.start()
    try:
        status, _ = await post_event(
            adapter, json.dumps({"type": "url_verification"})
        )
    finally:
        await adapter.stop()
    assert status == 400


async def test_url_verification_works_without_encrypt_key() -> None:
    """25c. 未配 Encrypt Key 时（飞书发明文、不带签名头），挑战仍必须能通。

    顺序是**先验签、再判挑战**：配了 Encrypt Key 时飞书连验证挑战都会签名
    加密（见上一个用例），所以验签必须在前；而没配 key 时验签这一步整体
    不存在（``crypto.enabled`` 为 False），挑战照样直达。
    """
    adapter = new_adapter([], encrypt_key="")
    await adapter.start()
    try:
        body = json.dumps({"type": "url_verification", "challenge": "CH-PLAIN"})
        status, text = await post_event(adapter, body)
    finally:
        await adapter.stop()
    assert status == 200
    assert json.loads(text) == {"challenge": "CH-PLAIN"}


# --------------------------------------------------------------------------- #
# 事件推送
# --------------------------------------------------------------------------- #


async def test_post_event_emits_message() -> None:
    """26. 明文事件（未开加密）→ emit 一条 IncomingMessage。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted, encrypt_key="")
    await adapter.start()
    try:
        status, text = await post_event(
            adapter, json.dumps(build_message_event("在吗"))
        )
        # handler 立即应答，emit 在后台 task 里；让出一次事件循环等它跑完。
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert status == 200
    assert json.loads(text) == {}
    assert len(emitted) == 1
    assert emitted[0].text == "在吗"
    assert emitted[0].platform == "lark"


async def test_post_encrypted_event_emits_message() -> None:
    """27. 加密事件 → 验签 + 解密 → emit。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted)
    await adapter.start()
    try:
        crypto = make_crypto()
        body, headers = encrypted_body(build_message_event("加密的"), crypto)
        status, _ = await post_event(adapter, body, headers)
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert status == 200
    assert len(emitted) == 1
    assert emitted[0].text == "加密的"


async def test_post_rejects_bad_signature() -> None:
    """28. 签名不对 → 403，且**不** emit。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted)
    await adapter.start()
    try:
        crypto = make_crypto()
        body, headers = encrypted_body(build_message_event("伪造的"), crypto)
        headers["X-Lark-Signature"] = "0" * 64
        status, _ = await post_event(adapter, body, headers)
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert status == 403
    assert emitted == []


async def test_post_rejects_tampered_body() -> None:
    """28b. body 被改一个字节 → 签名失效 → 403。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted)
    await adapter.start()
    try:
        crypto = make_crypto()
        body, headers = encrypted_body(build_message_event("原文"), crypto)
        tampered = body.replace("e", "f", 1)
        status, _ = await post_event(adapter, tampered, headers)
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert status == 403
    assert emitted == []


async def test_post_rejects_missing_signature_when_encryption_on() -> None:
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted)
    await adapter.start()
    try:
        crypto = make_crypto()
        body, _ = encrypted_body(build_message_event("x"), crypto)
        status, _ = await post_event(adapter, body)  # 不带签名头
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert status == 403
    assert emitted == []


async def test_post_rejects_wrong_verification_token() -> None:
    """29. Verification Token 不匹配 → 403（不是发给本应用的事件）。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted)
    await adapter.start()
    try:
        crypto = make_crypto()
        body, headers = encrypted_body(
            build_message_event("x", token="WRONG_TOKEN"), crypto
        )
        status, _ = await post_event(adapter, body, headers)
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert status == 403
    assert emitted == []


async def test_post_rejects_decrypt_failure() -> None:
    """解密失败必须返回 4xx：返回 200 会让飞书以为推送成功。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted)
    await adapter.start()
    try:
        crypto = make_crypto()
        body, headers = encrypted_body(build_message_event("x"), crypto)
        # 用另一个 key 重算签名（签名对，但解不出来）
        headers["X-Lark-Signature"] = compute_signature(
            ENCRYPT_KEY, headers["X-Lark-Request-Timestamp"],
            headers["X-Lark-Request-Nonce"], body,
        )
        # 把密文换成用别的 key 加密的
        other = make_crypto(encrypt_key="OTHER_KEY")
        body = json.dumps({"encrypt": other.encrypt('{"a":1}')})
        headers["X-Lark-Signature"] = compute_signature(
            ENCRYPT_KEY, headers["X-Lark-Request-Timestamp"],
            headers["X-Lark-Request-Nonce"], body,
        )
        status, _ = await post_event(adapter, body, headers)
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert status == 400
    assert emitted == []


async def test_post_rejects_bad_json() -> None:
    adapter = new_adapter([], encrypt_key="")
    await adapter.start()
    try:
        status, _ = await post_event(adapter, "这不是 json")
    finally:
        await adapter.stop()
    assert status == 400


async def test_deduplicates_event_id() -> None:
    """30. **关键**：同一个 event_id 推两次，只 emit 一次。

    飞书没在 3 秒内收到 200 会重推（event_id 不变）。不去重的话用户会看到
    bot 重复回复。
    """
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted, encrypt_key="")
    await adapter.start()
    try:
        payload = build_message_event("重复的", event_id="ev_DUP")
        body = json.dumps(payload)
        await post_event(adapter, body)
        await post_event(adapter, body)
        await post_event(adapter, body)
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert len(emitted) == 1


async def test_different_event_ids_both_emit() -> None:
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted, encrypt_key="")
    await adapter.start()
    try:
        await post_event(
            adapter, json.dumps(build_message_event("一", event_id="ev_A"))
        )
        await post_event(
            adapter, json.dumps(build_message_event("二", event_id="ev_B"))
        )
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert [m.text for m in emitted] == ["一", "二"]


async def test_app_sender_event_does_not_emit() -> None:
    """31. bot 自己发的消息不 emit（防死循环）。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted, encrypt_key="")
    await adapter.start()
    try:
        await post_event(
            adapter, json.dumps(build_message_event("我是 bot", sender_type="app"))
        )
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert emitted == []


async def test_non_message_event_is_ignored() -> None:
    """32. 非 im.message.receive_v1 事件 → 200 但不 emit。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted, encrypt_key="")
    await adapter.start()
    try:
        payload = build_message_event("x")
        payload["header"]["event_type"] = "im.chat.member.bot.added_v1"
        status, _ = await post_event(adapter, json.dumps(payload))
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert status == 200
    assert emitted == []


async def test_handler_not_blocked_by_slow_emit() -> None:
    """33. handler 必须**立即**应答：飞书只等 3 秒。

    用一个故意慢 0.5 秒的 emit，断言 POST 在 0.3 秒内就回来了。
    """
    emitted: list[IncomingMessage] = []
    adapter = LarkAdapter()

    async def slow_emit(msg: IncomingMessage) -> None:
        await asyncio.sleep(0.5)
        emitted.append(msg)

    config = dict(BASE_CONFIG)
    config["encrypt_key"] = ""
    adapter.attach(
        PluginContext(
            config=config,
            logger=make_plugin_logger("lark"),
            emit=slow_emit,
            plugin_name="lark",
        )
    )
    await adapter.start()
    try:
        started = asyncio.get_running_loop().time()
        status, _ = await post_event(
            adapter, json.dumps(build_message_event("慢"))
        )
        elapsed = asyncio.get_running_loop().time() - started
    finally:
        await adapter.stop()

    assert status == 200
    assert elapsed < 0.3, f"handler 被 emit 阻塞了 {elapsed:.2f}s"


async def test_emit_exception_does_not_crash_handler() -> None:
    """emit 抛异常 → 只记日志，回调已应答，服务不受影响。"""
    adapter = LarkAdapter()

    async def boom(_msg: IncomingMessage) -> None:
        raise RuntimeError("emit 炸了")

    config = dict(BASE_CONFIG)
    config["encrypt_key"] = ""
    adapter.attach(
        PluginContext(
            config=config,
            logger=make_plugin_logger("lark"),
            emit=boom,
            plugin_name="lark",
        )
    )
    await adapter.start()
    try:
        status, _ = await post_event(adapter, json.dumps(build_message_event("x")))
        await asyncio.sleep(0.05)
        # 服务还活着
        status2, _ = await _request(
            "GET", f"http://127.0.0.1:{adapter._port}/healthz"
        )
    finally:
        await adapter.stop()

    assert status == 200
    assert status2 == 200


async def test_post_without_start_returns_503() -> None:
    """未 start 时 ``_crypto`` 是 None → 503（而不是 500 堆栈）。"""
    adapter = new_adapter([])
    from aiohttp.test_utils import TestClient, TestServer

    app = web.Application()
    app.router.add_post(DEFAULT_PATH, adapter._handle_event)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(DEFAULT_PATH, data="{}")
        assert resp.status == 503
        await resp.text()


# =========================================================================== #
# 12. adapter —— send
# =========================================================================== #


async def test_send_calls_api_with_chat_id(mock_lark: MockLark) -> None:
    """34. ``send`` 用 chat_id 发（群和私聊同一条路）。"""
    mock_lark.on(TOKEN_PATH, {"code": 0, "tenant_access_token": "T", "expire": 7200})
    mock_lark.on(SEND_PATH, {"code": 0, "msg": "ok", "data": {"message_id": "om-9"}})

    adapter = new_adapter([])
    await adapter.start()
    point_api_at(adapter, mock_lark)
    try:
        await adapter.send(OutgoingMessage(channel_id=CHAT_ID, text="私聊回复"))
        await adapter.send(
            OutgoingMessage(channel_id=GROUP_CHAT_ID, text="群回复", is_group=True)
        )
    finally:
        await adapter.stop()

    sends = [c for c in mock_lark.calls if c["path"] == SEND_PATH]
    assert len(sends) == 2
    assert sends[0]["json"]["receive_id"] == CHAT_ID
    assert sends[1]["json"]["receive_id"] == GROUP_CHAT_ID
    assert json.loads(sends[0]["json"]["content"]) == {"text": "私聊回复"}


async def test_send_passes_reply_to(mock_lark: MockLark) -> None:
    mock_lark.on(TOKEN_PATH, {"code": 0, "tenant_access_token": "T", "expire": 7200})
    adapter = new_adapter([])
    await adapter.start()
    point_api_at(adapter, mock_lark)
    try:
        await adapter.send(
            OutgoingMessage(channel_id=CHAT_ID, text="x", reply_to_id="om-PREV")
        )
    finally:
        await adapter.stop()

    assert mock_lark.calls[-1]["json"]["reply_message_id"] == "om-PREV"


async def test_send_before_start_raises() -> None:
    adapter = new_adapter([])
    with pytest.raises(AdapterError):
        await adapter.send(OutgoingMessage(channel_id=CHAT_ID, text="x"))


async def test_send_empty_channel_raises(mock_lark: MockLark) -> None:
    adapter = new_adapter([])
    await adapter.start()
    point_api_at(adapter, mock_lark)
    try:
        # OutgoingMessage 本身会拒绝空 channel_id，这里直接构造一个绕过校验的
        msg = OutgoingMessage.__new__(OutgoingMessage)
        object.__setattr__(msg, "channel_id", "   ")
        object.__setattr__(msg, "text", "x")
        object.__setattr__(msg, "is_group", False)
        object.__setattr__(msg, "reply_to_id", "")
        object.__setattr__(msg, "as_voice", False)
        with pytest.raises(AdapterError, match="channel_id"):
            await adapter.send(msg)
    finally:
        await adapter.stop()


async def test_send_api_error_wrapped_as_adapter_error(mock_lark: MockLark) -> None:
    """35. API 错误包成 AdapterError（框架只认框架的异常类型）。"""
    mock_lark.on(TOKEN_PATH, {"code": 0, "tenant_access_token": "T", "expire": 7200})
    mock_lark.on(SEND_PATH, {"code": 230002, "msg": "bot not in chat"})
    adapter = new_adapter([])
    await adapter.start()
    point_api_at(adapter, mock_lark)
    try:
        with pytest.raises(AdapterError, match="发送飞书消息失败"):
            await adapter.send(OutgoingMessage(channel_id=CHAT_ID, text="x"))
    finally:
        await adapter.stop()


# =========================================================================== #
# 13. 插件清单与框架发现
# =========================================================================== #


def test_manifest_matches_class() -> None:
    from pathlib import Path

    plugin_dir = (
        Path(__file__).resolve().parent.parent
        / "jarvis_adapter"
        / "builtin"
        / "lark"
    )
    manifest = read_manifest(plugin_dir)

    assert manifest.name == "lark"
    assert manifest.entry_module == "adapter"
    assert manifest.entry_attr == "LarkAdapter"
    assert manifest.name == LarkAdapter.name
    assert manifest.version == LarkAdapter.version
    assert set(manifest.schema) == {
        "app_id",
        "app_secret",
        "encrypt_key",
        "verification_token",
        "bind",
        "port",
        "path",
        "bot_open_id",
        "base_url",
        "command_prefix",
    }
    for key in ("app_secret", "encrypt_key", "verification_token"):
        assert manifest.schema[key].get("secret") is True, key
    assert manifest.schema["app_id"]["required"] is True
    assert manifest.schema["app_secret"]["required"] is True
    assert manifest.schema["port"]["default"] == 8892
    assert manifest.schema["path"]["default"] == DEFAULT_PATH
    assert manifest.schema["command_prefix"]["default"] == "/"


def test_framework_can_discover_builtin_lark() -> None:
    """框架的目录扫描能认出这个插件（真实走一遍 plugin.toml + 动态导入）。

    注意与 wecom/qq 相同：框架通过合成包 ``_JARVIS_plugin_lark`` 加载，
    拿到的类对象与本文件静态 import 的不是同一个，所以断言名字而不是身份。
    """
    manager = PluginManager(include_entry_points=False)
    infos = manager.discover()
    info = next((i for i in infos if i.name == "lark"), None)
    assert info is not None, [i.name for i in infos]
    assert info.source == "builtin"
    assert info.cls.name == "lark"
    assert info.cls.version == "1.0.0"
    assert not getattr(info.cls, "__abstractmethods__", None)


def test_framework_can_load_with_valid_config() -> None:
    manager = PluginManager(include_entry_points=False)
    manager.discover()
    plugin = manager.load(
        "lark",
        {"app_id": APP_ID, "app_secret": APP_SECRET},
    )
    assert plugin.name == "lark"
    assert plugin.ctx.config["port"] == 8892
    assert plugin.ctx.config["bind"] == "0.0.0.0"
    assert plugin.ctx.config["path"] == DEFAULT_PATH
    assert plugin.ctx.config["encrypt_key"] == ""


def test_framework_rejects_missing_app_secret() -> None:
    from jarvis_adapter.errors import ConfigError

    manager = PluginManager(include_entry_points=False)
    manager.discover()
    with pytest.raises(ConfigError):
        manager.load("lark", {"app_id": APP_ID})


def test_plugin_package_imports_without_aiohttp_side_effects() -> None:
    """``crypto``/``convert`` 必须能单独 import（不连带 adapter 的 aiohttp）。

    做法：在子进程里只 import 这两个模块，断言 ``sys.modules`` 里没有
    ``jarvis_adapter.builtin.lark.adapter``。
    """
    import subprocess
    import sys
    from pathlib import Path

    core_root = Path(__file__).resolve().parent.parent
    code = (
        "import sys\n"
        "import jarvis_adapter.builtin.lark.crypto\n"
        "import jarvis_adapter.builtin.lark.convert\n"
        "assert 'jarvis_adapter.builtin.lark.adapter' not in sys.modules\n"
        "print('ok')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(core_root),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout
