"""企业微信插件（``jarvis_adapter/builtin/wecom/``）测试。

四层，与四个模块一一对应：

1. **``crypto``**：签名、解密、填充、长度、corp_id。用**官方文档的测试向量**，
   而不是自己加密再自己解（往返测试只能证明"自洽"，证明不了"和真实算法一致"）。
2. **``api``**：token 缓存、失效重试、限流退避、网络错误。用本地 aiohttp
   mock server 真跑 HTTP 往返。
3. **``convert``**：XML → IncomingMessage 的全部边界。
4. **``adapter``**：回调服务（GET 验 URL / POST 收消息）、``send``、``stop``
   幂等。用 ``aiohttp.test_utils`` 的 TestServer **不占固定端口**。

测试向量的来源
--------------
``OFFICIAL_*`` 常量全部来自企业微信官方文档《加解密方案说明》的「举例说明」
章节（https://developer.work.weixin.qq.com/document/path/90968）：

- corpid = ``wx5823bf96d3bd56c7``
- token = ``QDG6eK``
- EncodingAESKey = ``jWmYm7qr5nMoAUwZRjGtBxmz3KA1tkAj3ykkR6q2B2C``
- 回调 XML 里的 ``Encrypt`` 与 ``msg_signature``
  = ``477715d11cdb4164915debcba66cb864d751f3e6``（timestamp 1409659813，
  nonce 1372623149）

文档明确给出了解密后的明文，因此我们既验证"签名算法"，也验证"解密算法"
（包括 msg_len、receiveid 的位置）。这一点往返测试做不到。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct
from typing import Any

import pytest
from aiohttp import web

from jarvis_adapter.context import PluginContext, make_plugin_logger
from jarvis_adapter.errors import AdapterError
from jarvis_adapter.manager import PluginManager, read_manifest
from jarvis_adapter.message import IncomingMessage, OutgoingMessage

from jarvis_adapter.builtin.wecom.adapter import DEFAULT_PATH, WeComAdapter
from jarvis_adapter.builtin.wecom.api import (
    TOKEN_TTL_SECONDS,
    TokenError,
    WeComApi,
    WeComApiError,
    WeComRateLimited,
)
from jarvis_adapter.builtin.wecom.convert import (
    CallbackXmlError,
    parse_callback_envelope,
    parse_plain_message,
    xml_to_message,
)
from jarvis_adapter.builtin.wecom.crypto import (
    CryptoError,
    DecryptError,
    SignatureError,
    WeComCrypto,
    compute_signature,
)

# --------------------------------------------------------------------------- #
# 官方测试向量（企业微信文档《加解密方案说明》举例说明）
# --------------------------------------------------------------------------- #

OFFICIAL_CORP_ID = "wx5823bf96d3bd56c7"
OFFICIAL_TOKEN = "QDG6eK"
OFFICIAL_AES_KEY = "jWmYm7qr5nMoAUwZRjGtBxmz3KA1tkAj3ykkR6q2B2C"
OFFICIAL_TIMESTAMP = "1409659813"
OFFICIAL_NONCE = "1372623149"
OFFICIAL_SIGNATURE = "477715d11cdb4164915debcba66cb864d751f3e6"
OFFICIAL_ENCRYPT = (
    "RypEvHKD8QQKFhvQ6QleEB4J58tiPdvo+rtK1I9qca6aM/wvqnLSV5zEPeusUiX5L5X/0lWfrf0Q"
    "ADHHhGd3QczcdCUpj911L3vg3W/sYYvuJTs3TUUkSUXxaccAS0qhxchrRYt66wiSpGLYL42aM6A8"
    "dTT+6k4aSknmPj48kzJs8qLjvd4Xgpue06DOdnLxAUHzM6+kDZ+HMZfJYuR+LtwGc2hgf5gsijff"
    "0ekUNXZiqATP7PF5mZxZ3Izoun1s4zG4LUMnvw2r+KqCKIw+3IQH03v+BCA9nMELNqbSf6tiWSrX"
    "JB3LAVGUcallcrw8V2t9EL4EhzJWrQUax5wLVMNS0+rUPA3k22Ncx4XXZS9o0MBH27Bo6BpNelZp"
    "S+/uh9KsNlY6bHCmJU9p8g7m3fVKn28H3KDYA5Pl/T8Z1ptDAVe0lXdQ2YoyyH2uyPIGHBZZIs2p"
    "DBS8R07+qN+E7Q=="
)
#: 官方给出的解密后明文（逐字照抄，含换行）
OFFICIAL_PLAIN_XML = (
    "<xml><ToUserName><![CDATA[wx5823bf96d3bd56c7]]></ToUserName>\n"
    "<FromUserName><![CDATA[mycreate]]></FromUserName>\n"
    "<CreateTime>1409659813</CreateTime>\n"
    "<MsgType><![CDATA[text]]></MsgType>\n"
    "<Content><![CDATA[hello]]></Content>\n"
    "<MsgId>4561255354251345929</MsgId>\n"
    "<AgentID>218</AgentID>\n"
    "</xml>"
)


def official_crypto(receive_id: str = OFFICIAL_CORP_ID) -> WeComCrypto:
    return WeComCrypto(OFFICIAL_TOKEN, OFFICIAL_AES_KEY, receive_id)


# --------------------------------------------------------------------------- #
# 报文构造工具
# --------------------------------------------------------------------------- #


def build_plain_xml(
    *,
    from_user: str = "zhangsan",
    msg_type: str = "text",
    content: str = "你好",
    create_time: str = "1700000000",
    msg_id: str = "1234567890123456",
    agent_id: str = "1000002",
    to_user: str = OFFICIAL_CORP_ID,
    event: str = "",
) -> str:
    """造一条"解密后的明文 XML"，字段与真实回调一致。"""
    parts = [
        f"<ToUserName><![CDATA[{to_user}]]></ToUserName>",
        f"<FromUserName><![CDATA[{from_user}]]></FromUserName>",
        f"<CreateTime>{create_time}</CreateTime>",
        f"<MsgType><![CDATA[{msg_type}]]></MsgType>",
    ]
    if msg_type == "event":
        parts.append(f"<Event><![CDATA[{event}]]></Event>")
    else:
        parts.append(f"<Content><![CDATA[{content}]]></Content>")
    if msg_id:
        parts.append(f"<MsgId>{msg_id}</MsgId>")
    if agent_id:
        parts.append(f"<AgentID>{agent_id}</AgentID>")
    return "<xml>" + "".join(parts) + "</xml>"


def build_encrypted_envelope(
    crypto: WeComCrypto,
    plain_xml: str,
    *,
    timestamp: str = OFFICIAL_TIMESTAMP,
    nonce: str = OFFICIAL_NONCE,
    agent_id: str = "1000002",
) -> tuple[str, str]:
    """加密明文，返回 ``(envelope_xml, msg_signature)``。"""
    encrypt = crypto.encrypt(plain_xml)
    signature = crypto.signature(timestamp, nonce, encrypt)
    envelope = (
        "<xml>"
        f"<ToUserName><![CDATA[{OFFICIAL_CORP_ID}]]></ToUserName>"
        f"<Encrypt><![CDATA[{encrypt}]]></Encrypt>"
        f"<AgentID><![CDATA[{agent_id}]]></AgentID>"
        "</xml>"
    )
    return envelope, signature


# --------------------------------------------------------------------------- #
# 1. 签名
# --------------------------------------------------------------------------- #


def test_official_signature_matches() -> None:
    """1. 官方向量的签名必须**逐字**算出同一个值。

    这条是整份文件里最重要的一条：签名算法只要差一个字节（比如加了分隔符、
    或对参数名而不是参数值排序），企业微信的回调全部会被我们拒掉，
    而后台只会显示「回调 URL 验证失败」。
    """
    sig = compute_signature(
        OFFICIAL_TOKEN, OFFICIAL_TIMESTAMP, OFFICIAL_NONCE, OFFICIAL_ENCRYPT
    )
    assert sig == OFFICIAL_SIGNATURE


def test_signature_sorts_by_value_not_name() -> None:
    """签名排序对象是四个**参数值**，不是参数名。

    用一个反例守住：如果实现里写成了 ``"".join(sorted(["nonce","timestamp",
    "token","encrypt"]))`` 再拼值，结果会不同。
    """
    sig = compute_signature("t", "1", "2", "e")
    # 手算：(token,ts,nonce,encrypt) 四个值排序后是 "1","2","e","t"
    expected = hashlib.sha1(b"12et").hexdigest()
    assert sig == expected


def test_verify_signature_accepts_uppercase() -> None:
    """企业微信给小写，但人工调试时可能粘成大写。比较前统一小写。"""
    crypto = official_crypto()
    crypto.verify_signature(
        OFFICIAL_SIGNATURE.upper(),
        OFFICIAL_TIMESTAMP,
        OFFICIAL_NONCE,
        OFFICIAL_ENCRYPT,
    )


def test_verify_signature_rejects_wrong_token() -> None:
    """2. 签名错误 → 拒绝。"""
    crypto = WeComCrypto("wrong-token", OFFICIAL_AES_KEY, OFFICIAL_CORP_ID)
    with pytest.raises(SignatureError):
        crypto.verify_signature(
            OFFICIAL_SIGNATURE,
            OFFICIAL_TIMESTAMP,
            OFFICIAL_NONCE,
            OFFICIAL_ENCRYPT,
        )


def test_verify_signature_rejects_tampered_body() -> None:
    """密文被改一个字符 → 签名不匹配（这正是签名要防的）。"""
    crypto = official_crypto()
    tampered = OFFICIAL_ENCRYPT[:-4] + "AAA="
    with pytest.raises(SignatureError):
        crypto.verify_signature(
            OFFICIAL_SIGNATURE, OFFICIAL_TIMESTAMP, OFFICIAL_NONCE, tampered
        )


def test_verify_signature_rejects_missing_signature() -> None:
    crypto = official_crypto()
    with pytest.raises(SignatureError, match="缺少 msg_signature"):
        crypto.verify_signature(
            "", OFFICIAL_TIMESTAMP, OFFICIAL_NONCE, OFFICIAL_ENCRYPT
        )


# --------------------------------------------------------------------------- #
# 2. 解密（官方向量）
# --------------------------------------------------------------------------- #


def test_official_decrypt_returns_documented_plaintext() -> None:
    """3. 解官方密文，必须得到文档里那份明文，逐字符相等。

    这一条同时验证了三件事：
    - AESKey 的推导（43 字符 + "=" → 32 字节）
    - IV 取密钥前 16 字节
    - 明文布局（16 随机 + 4 长度 + msg + receiveid）
    """
    crypto = official_crypto()
    assert crypto.decrypt(OFFICIAL_ENCRYPT) == OFFICIAL_PLAIN_XML


def test_official_decrypt_skips_receive_id_when_unset() -> None:
    """receive_id 为空表示不校验（个人主体第三方应用的场景）。"""
    crypto = WeComCrypto(OFFICIAL_TOKEN, OFFICIAL_AES_KEY, "")
    assert crypto.decrypt(OFFICIAL_ENCRYPT) == OFFICIAL_PLAIN_XML


def test_decrypt_rejects_wrong_corp_id() -> None:
    """5. corp_id 不匹配 → 报错。

    多应用共用一个回调 URL、或把别家的 EncodingAESKey 粘进来时，
    密钥可能对得上但 receiveid 对不上。必须拒绝——否则我们会把发给
    别的企业的消息当成自己的来处理。
    """
    crypto = WeComCrypto(OFFICIAL_TOKEN, OFFICIAL_AES_KEY, "wx0000000000000000")
    with pytest.raises(DecryptError, match="receiveid 不匹配"):
        crypto.decrypt(OFFICIAL_ENCRYPT)


def test_decrypt_any_ignores_receive_id() -> None:
    """``decrypt_any`` 是排查工具：不校验 receiveid。"""
    crypto = WeComCrypto(OFFICIAL_TOKEN, OFFICIAL_AES_KEY, "wx-wrong")
    assert crypto.decrypt_any(OFFICIAL_ENCRYPT) == OFFICIAL_PLAIN_XML


def test_decrypt_rejects_bad_base64() -> None:
    crypto = official_crypto()
    with pytest.raises(DecryptError, match="Base64"):
        crypto.decrypt("这不是base64!!!")


def test_decrypt_rejects_empty_encrypt() -> None:
    crypto = official_crypto()
    with pytest.raises(DecryptError, match="Encrypt 为空"):
        crypto.decrypt("")


def test_decrypt_rejects_non_block_aligned_ciphertext() -> None:
    """AES-CBC 的密文长度必须是 16 的整数倍。"""
    crypto = official_crypto()
    bad = base64.b64encode(b"x" * 17).decode()
    with pytest.raises(DecryptError, match="16 的整数倍"):
        crypto.decrypt(bad)


def test_decrypt_rejects_bad_padding() -> None:
    """4. padding 错 → 报错。

    造法：用**正确的**密钥加密一段合法明文，然后把密文的最后一个字节翻转。
    CBC 下这会破坏最后一个明文分组，填充字节变成随机值。
    """
    crypto = official_crypto()
    raw = bytearray(base64.b64decode(OFFICIAL_ENCRYPT))
    raw[-1] ^= 0xFF  # 破坏最后一个分组 → 填充字节变成随机值
    with pytest.raises(DecryptError, match="填充"):
        crypto.decrypt(base64.b64encode(bytes(raw)).decode())


def test_decrypt_rejects_padding_value_out_of_range() -> None:
    """填充值必须落在 1..32。构造一个"解出来最后一字节是 0"的密文。

    这种明文在真实世界里意味着"密钥不对"：随机解出来的尾部字节落在
    合法区间之外的概率约 30%，剩下的会伪装成合法填充——所以填充值校验
    是第一道闸，末尾内容校验（``tail == bytes([pad])*pad``）是第二道。
    """
    key = base64.b64decode(OFFICIAL_AES_KEY + "=")
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    # 24 字节有效载荷 + 40 个 0x00 补齐到 64 字节：最后一字节是 0，
    # 不是合法填充值。
    payload = b"\x00" * 16 + struct.pack(">I", 0) + b"corp"
    padded = payload + b"\x00" * (64 - len(payload))
    assert len(padded) == 64 and padded[-1] == 0
    ct = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor().update(padded)

    crypto = official_crypto()
    with pytest.raises(DecryptError, match="填充"):
        crypto.decrypt(base64.b64encode(ct).decode())


def test_decrypt_rejects_length_field_overflow() -> None:
    """6. 长度字段越界 → 报错。

    手工构造：msg_len 写成 0xFFFFFFFF，但实际只有几个字节的负载。
    不做这个校验的话，切片会静默返回空串 / 越界内容。
    """
    key = base64.b64decode(OFFICIAL_AES_KEY + "=")
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    pl = b"\x00" * 16 + struct.pack(">I", 0xFFFFFFFF) + b"short"
    pad = 32 - (len(pl) % 32)
    padded = pl + bytes([pad]) * pad
    ct = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor().update(padded)

    crypto = official_crypto()
    with pytest.raises(DecryptError, match="msg_len"):
        crypto.decrypt(base64.b64encode(ct).decode())


def test_decrypt_rejects_truncated_body() -> None:
    """解密后不足 20 字节（连头部都不完整）。"""
    key = base64.b64decode(OFFICIAL_AES_KEY + "=")
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    pl = b"\x01" * 10
    pad = 32 - (len(pl) % 32)
    padded = pl + bytes([pad]) * pad
    ct = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor().update(padded)

    crypto = official_crypto()
    with pytest.raises(DecryptError, match="最小头部"):
        crypto.decrypt(base64.b64encode(ct).decode())


# --------------------------------------------------------------------------- #
# 3. 加密（往返）+ 配置校验
# --------------------------------------------------------------------------- #


def test_roundtrip_encrypt_decrypt() -> None:
    """往返测试**作为补充**：证明 encrypt() 与 decrypt() 互为逆运算。

    这不是"和真实算法一致"的证据——那个由官方向量负责。往返只保证
    我们自己造的测试数据（后面 adapter 测试要用）是自洽的。
    """
    crypto = official_crypto()
    plain = "<xml><Content><![CDATA[往返 ✅ emoji]]></Content></xml>"
    cipher = crypto.encrypt(plain)
    assert crypto.decrypt(cipher) == plain


def test_encrypt_uses_32_byte_block_padding() -> None:
    """填充块是 32 字节（官方库行为），不是 AES 的 16。"""
    crypto = official_crypto()
    cipher = base64.b64decode(crypto.encrypt("x"))
    assert len(cipher) % 32 == 0


@pytest.mark.parametrize("key_len", [0, 1, 42, 44, 100])
def test_crypto_rejects_wrong_key_length(key_len: int) -> None:
    with pytest.raises(CryptoError, match="43 个字符"):
        WeComCrypto("token", "A" * key_len, "corp")


def test_crypto_rejects_empty_token() -> None:
    with pytest.raises(CryptoError, match="callback_token"):
        WeComCrypto("", OFFICIAL_AES_KEY, "corp")


def test_verify_url_composes_signature_and_decrypt() -> None:
    """``verify_url`` = 验签 + 解密。URL 验证就用它。"""
    crypto = official_crypto()
    # 官方没有给 echostr 的样例，这里自己造一个（同样的算法）。
    echo_plain = "echo-1234567890"
    echostr = crypto.encrypt(echo_plain)
    sig = crypto.signature(OFFICIAL_TIMESTAMP, OFFICIAL_NONCE, echostr)
    assert (
        crypto.verify_url(sig, OFFICIAL_TIMESTAMP, OFFICIAL_NONCE, echostr)
        == echo_plain
    )


def test_crypto_verify_url_rejects_bad_signature() -> None:
    """``verify_url`` 在签名错误时拒绝（纯函数层）。"""
    crypto = official_crypto()
    echostr = crypto.encrypt("echo")
    with pytest.raises(SignatureError):
        crypto.verify_url("deadbeef", OFFICIAL_TIMESTAMP, OFFICIAL_NONCE, echostr)


# --------------------------------------------------------------------------- #
# 4. convert：信封解析
# --------------------------------------------------------------------------- #


def test_parse_envelope() -> None:
    envelope, _ = build_encrypted_envelope(official_crypto(), build_plain_xml())
    parsed = parse_callback_envelope(envelope)
    assert parsed["encrypt"]
    assert parsed["to_user_name"] == OFFICIAL_CORP_ID
    assert parsed["agent_id"] == "1000002"


def test_parse_envelope_requires_encrypt() -> None:
    with pytest.raises(CallbackXmlError, match="Encrypt"):
        parse_callback_envelope("<xml><ToUserName>x</ToUserName></xml>")


def test_parse_envelope_rejects_bad_xml() -> None:
    with pytest.raises(CallbackXmlError, match="解析失败"):
        parse_callback_envelope("<xml><unclosed></xml>")


def test_parse_envelope_rejects_wrong_root() -> None:
    with pytest.raises(CallbackXmlError, match="根节点"):
        parse_callback_envelope("<root><Encrypt>x</Encrypt></root>")


def test_parse_envelope_rejects_empty_body() -> None:
    with pytest.raises(CallbackXmlError, match="为空"):
        parse_callback_envelope("   ")


# --------------------------------------------------------------------------- #
# 5. convert：明文消息
# --------------------------------------------------------------------------- #


def test_parse_plain_message_fields() -> None:
    fields = parse_plain_message(build_plain_xml(content="早上好"))
    assert fields["from_user_name"] == "zhangsan"
    assert fields["msg_type"] == "text"
    assert fields["content"] == "早上好"
    assert fields["msg_id"] == "1234567890123456"
    assert fields["agent_id"] == "1000002"
    assert fields["create_time"] == "1700000000"


def test_parse_official_plain_xml() -> None:
    """官方明文也能解析（验证对换行/缩进/CDATA 的容错）。"""
    fields = parse_plain_message(OFFICIAL_PLAIN_XML)
    assert fields["from_user_name"] == "mycreate"
    assert fields["content"] == "hello"
    assert fields["msg_id"] == "4561255354251345929"


def test_text_message_to_incoming() -> None:
    """13. 文本消息 → IncomingMessage。"""
    msg = xml_to_message(build_plain_xml(content="你好呀"))
    assert msg is not None
    assert msg.platform == "wecom"
    assert msg.text == "你好呀"
    assert msg.user_id == "zhangsan"
    # 应用消息是私聊形态：channel_id 就是 userid
    assert msg.channel_id == "zhangsan"
    assert msg.is_group is False
    assert msg.mentions_me is False
    assert msg.is_command is False
    assert msg.message_id == "1234567890123456"
    assert msg.timestamp_ms == 1_700_000_000_000


@pytest.mark.parametrize(
    ("msg_type", "expected"),
    [
        ("image", "[图片]"),
        ("voice", "[语音]"),
        ("video", "[视频]"),
        ("location", "[位置]"),
        ("link", "[链接]"),
    ],
)
def test_non_text_message_becomes_placeholder(msg_type: str, expected: str) -> None:
    """14. 非文本（image/voice/…）→ 占位符。"""
    msg = xml_to_message(build_plain_xml(msg_type=msg_type, content="ignored"))
    assert msg is not None
    assert msg.text == expected


def test_unknown_msg_type_becomes_bracket_placeholder() -> None:
    """15. 未知 MsgType → ``[类型名]``。"""
    msg = xml_to_message(build_plain_xml(msg_type="weird_thing", content="x"))
    assert msg is not None
    assert msg.text == "[weird_thing]"


def test_unknown_msg_type_case_insensitive() -> None:
    """真实报文里 MsgType 都是小写，但别因为大写就崩。"""
    msg = xml_to_message(build_plain_xml(msg_type="IMAGE", content="x"))
    assert msg is not None
    assert msg.text == "[图片]"


def test_empty_content_returns_none() -> None:
    """16. 空 Content → None。"""
    assert xml_to_message(build_plain_xml(content="")) is None
    assert xml_to_message(build_plain_xml(content="   ")) is None


def test_event_returns_none() -> None:
    """事件（菜单点击/进入应用）不是聊天消息。"""
    msg = xml_to_message(build_plain_xml(msg_type="event", event="click"))
    assert msg is None


def test_missing_from_user_returns_none() -> None:
    assert xml_to_message(build_plain_xml(from_user="")) is None


def test_agent_id_mismatch_returns_none() -> None:
    """多应用共用回调 URL 时靠 AgentID 分流。"""
    msg = xml_to_message(build_plain_xml(agent_id="999"), expected_agent_id="1000002")
    assert msg is None


def test_agent_id_match_passes() -> None:
    msg = xml_to_message(
        build_plain_xml(agent_id="1000002"), expected_agent_id="1000002"
    )
    assert msg is not None


def test_missing_agent_id_in_xml_is_tolerated() -> None:
    """报文没有 AgentID（某些事件）时不因校验配置而丢弃。"""
    msg = xml_to_message(build_plain_xml(agent_id=""), expected_agent_id="1000002")
    assert msg is not None


def test_command_prefix_detected_and_stripped() -> None:
    msg = xml_to_message(build_plain_xml(content="/help 一下"), command_prefix="/")
    assert msg is not None
    assert msg.is_command is True
    assert msg.text == "help 一下"


def test_command_prefix_empty_disables_detection() -> None:
    msg = xml_to_message(build_plain_xml(content="/help"), command_prefix="")
    assert msg is not None
    assert msg.is_command is False
    assert msg.text == "/help"


def test_prefix_not_at_start_is_not_command() -> None:
    msg = xml_to_message(build_plain_xml(content="请看 /help"), command_prefix="/")
    assert msg is not None
    assert msg.is_command is False
    assert msg.text == "请看 /help"


def test_timestamp_seconds_to_millis() -> None:
    msg = xml_to_message(build_plain_xml(create_time="1348831860"))
    assert msg is not None
    assert msg.timestamp_ms == 1_348_831_860_000


def test_timestamp_already_millis_is_kept() -> None:
    msg = xml_to_message(build_plain_xml(create_time="1700000000000"))
    assert msg is not None
    assert msg.timestamp_ms == 1_700_000_000_000


def test_timestamp_invalid_is_zero() -> None:
    msg = xml_to_message(build_plain_xml(create_time="not-a-number"))
    assert msg is not None
    assert msg.timestamp_ms == 0


def test_raw_carries_envelope_and_xml() -> None:
    raw = {"xml": "<x/>"}
    msg = xml_to_message(build_plain_xml(), raw=raw)
    assert msg is not None
    assert msg.raw is raw


def test_bad_xml_returns_none_not_raise() -> None:
    """畸形报文不抛异常：回调服务崩了会连带三条重试都失败。"""
    assert xml_to_message("<xml><broken>") is None


# --------------------------------------------------------------------------- #
# 6. api：用一个"能按脚本回应"的本地 aiohttp 服务
# --------------------------------------------------------------------------- #


class MockWeCom:
    """企业微信 API 的本地桩。

    为什么真起一个 HTTP 服务而不是 patch ``aiohttp.ClientSession``：
    patch 掉 session 会掩盖"URL 拼错""参数放 query 还是 body""状态码怎么处理"
    这三类错误，而它们恰好是最容易写错的地方。这里走真实往返，
    只把"企业微信的实现"换成"按脚本回应"。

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

    async def __aenter__(self) -> "MockWeCom":
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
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
        self.calls.append(
            {
                "method": request.method,
                "path": path,
                "query": dict(request.query),
                "body": body,
                "json": None,
            }
        )
        if body:
            import json as _json

            try:
                self.calls[-1]["json"] = _json.loads(body)
            except ValueError:
                pass

        if self.raw_body is not None:
            return web.Response(text=self.raw_body, status=self.status)
        queue = self.script.get(path) or [{"errcode": 0, "errmsg": "ok"}]
        payload = queue[0] if len(queue) == 1 else queue.pop(0)
        return web.json_response(payload, status=self.status)


@pytest.fixture
async def mock_wecom():
    async with MockWeCom() as server:
        yield server


def make_api(mock: MockWeCom, **overrides: Any) -> WeComApi:
    kwargs: dict[str, Any] = {
        "corp_id": OFFICIAL_CORP_ID,
        "corp_secret": "secret-abc",
        "agent_id": 1000002,
        "base_url": mock.base_url,
    }
    kwargs.update(overrides)
    return WeComApi(**kwargs)


async def test_get_token_success_and_cached(mock_wecom: MockWeCom) -> None:
    """7. 获取 token 成功 → 缓存；8. 未过期不重复请求。"""
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "TOKEN-1", "expires_in": 7200},
    )
    api = make_api(mock_wecom)
    try:
        assert await api.get_token() == "TOKEN-1"
        assert await api.get_token() == "TOKEN-1"
        assert await api.get_token() == "TOKEN-1"
    finally:
        await api.close()

    assert mock_wecom.count("/cgi-bin/gettoken") == 1
    assert api.token_fetches == 1


async def test_get_token_refreshes_after_expiry(mock_wecom: MockWeCom) -> None:
    """9. token 过期 → 自动刷新。用可控时钟，不 sleep。"""
    now = [1000.0]
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "TOKEN-A", "expires_in": 7200},
        {"errcode": 0, "access_token": "TOKEN-B", "expires_in": 7200},
    )
    api = make_api(mock_wecom, clock=lambda: now[0])
    try:
        assert await api.get_token() == "TOKEN-A"
        # 提前 300s 过期：6900 秒后才该刷新
        now[0] += 6800
        assert await api.get_token() == "TOKEN-A"
        # 越过 7200-300=6900 的边界
        now[0] += 200
        assert await api.get_token() == "TOKEN-B"
    finally:
        await api.close()

    assert mock_wecom.count("/cgi-bin/gettoken") == 2


async def test_get_token_margin_never_eats_whole_ttl(mock_wecom: MockWeCom) -> None:
    """``expires_in`` 异常小（如 200s）时，提前量不能把有效期吃成负数。

    若直接 ``expires_in - 300``，会得到 -100 → 每次都刷新 → 配额烧光。
    """
    now = [0.0]
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "T", "expires_in": 200},
    )
    api = make_api(mock_wecom, clock=lambda: now[0])
    try:
        await api.get_token()
        now[0] += 50  # 还在有效期内（提前量应为 100，即 100s 后过期）
        await api.get_token()
    finally:
        await api.close()
    assert mock_wecom.count("/cgi-bin/gettoken") == 1


async def test_get_token_failure_raises_token_error(mock_wecom: MockWeCom) -> None:
    mock_wecom.on(
        "/cgi-bin/gettoken", {"errcode": 40013, "errmsg": "invalid corpid"}
    )
    api = make_api(mock_wecom)
    try:
        with pytest.raises(TokenError, match="40013"):
            await api.get_token()
    finally:
        await api.close()
    assert api._token == ""


async def test_send_text_posts_expected_body(mock_wecom: MockWeCom) -> None:
    """``send_text`` 的请求形状：touser / msgtype / agentid / text.content。"""
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "TOK", "expires_in": 7200},
    )
    mock_wecom.on("/cgi-bin/message/send", {"errcode": 0, "errmsg": "ok", "msgid": "M1"})
    api = make_api(mock_wecom)
    try:
        result = await api.send_text(to_user="zhangsan", content="你好")
    finally:
        await api.close()

    assert result["msgid"] == "M1"
    call = next(c for c in mock_wecom.calls if c["path"] == "/cgi-bin/message/send")
    assert call["query"]["access_token"] == "TOK"
    assert call["json"] == {
        "touser": "zhangsan",
        "msgtype": "text",
        "agentid": 1000002,
        "text": {"content": "你好"},
    }


async def test_send_text_requires_agent_id(mock_wecom: MockWeCom) -> None:
    api = make_api(mock_wecom, agent_id=0)
    try:
        with pytest.raises(WeComApiError, match="agent_id"):
            await api.send_text(to_user="u", content="x")
    finally:
        await api.close()


async def test_send_text_retries_once_on_40014(mock_wecom: MockWeCom) -> None:
    """10. errcode 40014 → 刷新 token 后重试一次（只一次）。"""
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "OLD", "expires_in": 7200},
        {"errcode": 0, "access_token": "NEW", "expires_in": 7200},
    )
    mock_wecom.on(
        "/cgi-bin/message/send",
        {"errcode": 40014, "errmsg": "invalid access_token"},
        {"errcode": 0, "errmsg": "ok", "msgid": "M2"},
    )
    api = make_api(mock_wecom)
    try:
        result = await api.send_text(to_user="u", content="x")
    finally:
        await api.close()

    assert result["msgid"] == "M2"
    sent = [c for c in mock_wecom.calls if c["path"] == "/cgi-bin/message/send"]
    assert len(sent) == 2
    # 第二次用的是刷新后的 token
    assert sent[0]["query"]["access_token"] == "OLD"
    assert sent[1]["query"]["access_token"] == "NEW"
    assert mock_wecom.count("/cgi-bin/gettoken") == 2


async def test_send_text_gives_up_after_second_40014(mock_wecom: MockWeCom) -> None:
    """刷新后仍 40014 → 抛错，不再无限重试。"""
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "T1", "expires_in": 7200},
    )
    mock_wecom.on(
        "/cgi-bin/message/send",
        {"errcode": 40014, "errmsg": "invalid access_token"},
    )
    api = make_api(mock_wecom)
    try:
        with pytest.raises(WeComApiError, match="40014"):
            await api.send_text(to_user="u", content="x")
    finally:
        await api.close()

    sent = [c for c in mock_wecom.calls if c["path"] == "/cgi-bin/message/send"]
    assert len(sent) == 2  # 原始 + 一次重试，没有第三次


async def test_send_text_retries_on_42001(mock_wecom: MockWeCom) -> None:
    """42001（token 过期）走同一条重试路径。"""
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "A", "expires_in": 7200},
        {"errcode": 0, "access_token": "B", "expires_in": 7200},
    )
    mock_wecom.on(
        "/cgi-bin/message/send",
        {"errcode": 42001, "errmsg": "access_token expired"},
        {"errcode": 0, "msgid": "M3"},
    )
    api = make_api(mock_wecom)
    try:
        result = await api.send_text(to_user="u", content="x")
    finally:
        await api.close()
    assert result["msgid"] == "M3"


async def test_send_text_backs_off_on_45009(mock_wecom: MockWeCom) -> None:
    """11. errcode 45009 → 退避后重试（可配置次数）。"""
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "T", "expires_in": 7200},
    )
    mock_wecom.on(
        "/cgi-bin/message/send",
        {"errcode": 45009, "errmsg": "api freq out of limit"},
        {"errcode": 0, "msgid": "M4"},
    )
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    api = make_api(mock_wecom, sleep=fake_sleep)
    try:
        result = await api.send_text(to_user="u", content="x")
    finally:
        await api.close()

    assert result["msgid"] == "M4"
    assert slept == [1.0]  # 第一次退避 1s
    assert mock_wecom.count("/cgi-bin/message/send") == 2


async def test_send_text_raises_rate_limited_when_backoff_exhausted(
    mock_wecom: MockWeCom,
) -> None:
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "T", "expires_in": 7200},
    )
    mock_wecom.on(
        "/cgi-bin/message/send", {"errcode": 45009, "errmsg": "api freq out of limit"}
    )
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    api = make_api(mock_wecom, sleep=fake_sleep, max_rate_limit_retries=2)
    try:
        with pytest.raises(WeComRateLimited):
            await api.send_text(to_user="u", content="x")
    finally:
        await api.close()

    # 2 次退避：1s、2s（指数）
    assert slept == [1.0, 2.0]


async def test_other_errcode_raises_immediately(mock_wecom: MockWeCom) -> None:
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "T", "expires_in": 7200},
    )
    mock_wecom.on(
        "/cgi-bin/message/send",
        {"errcode": 81013, "errmsg": "user & party & tag all invalid"},
    )
    api = make_api(mock_wecom)
    try:
        with pytest.raises(WeComApiError) as excinfo:
            await api.send_text(to_user="u", content="x")
    finally:
        await api.close()
    assert excinfo.value.errcode == 81013
    assert mock_wecom.count("/cgi-bin/message/send") == 1


async def test_network_error_raises_adapter_error(mock_wecom: MockWeCom) -> None:
    """12. 网络错误 → 抛 AdapterError（而不是裸 aiohttp 异常）。"""
    api = WeComApi(
        corp_id="c",
        corp_secret="s",
        agent_id=1,
        # 指向一个必然拒绝连接的端口
        base_url="http://127.0.0.1:1",
        timeout_seconds=2.0,
    )
    try:
        with pytest.raises(AdapterError):
            await api.get_token()
    finally:
        await api.close()


async def test_http_500_raises_adapter_error(mock_wecom: MockWeCom) -> None:
    mock_wecom.status = 500
    mock_wecom.raw_body = "upstream boom"
    api = make_api(mock_wecom)
    try:
        with pytest.raises(AdapterError, match="HTTP 500"):
            await api.get_token()
    finally:
        await api.close()


async def test_non_json_response_raises(mock_wecom: MockWeCom) -> None:
    mock_wecom.raw_body = "<html>not json</html>"
    api = make_api(mock_wecom)
    try:
        with pytest.raises(AdapterError, match="不是 JSON"):
            await api.get_token()
    finally:
        await api.close()


async def test_concurrent_token_requests_fetch_once(mock_wecom: MockWeCom) -> None:
    """``asyncio.Lock`` 串行化：并发 8 个请求只 gettoken 一次。

    这是"两个协程同时 gettoken 导致前一个 token 立刻失效"那个坑的防线。
    """
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "T", "expires_in": 7200},
    )
    api = make_api(mock_wecom)
    try:
        results = await asyncio.gather(*[api.get_token() for _ in range(8)])
    finally:
        await api.close()

    assert set(results) == {"T"}
    assert mock_wecom.count("/cgi-bin/gettoken") == 1


async def test_webhook_send(mock_wecom: MockWeCom) -> None:
    mock_wecom.on("/cgi-bin/webhook/send", {"errcode": 0, "errmsg": "ok"})
    api = make_api(mock_wecom, webhook_key="KEY-123")
    try:
        await api.send_webhook_text("通知：部署完成")
    finally:
        await api.close()

    call = next(c for c in mock_wecom.calls if c["path"] == "/cgi-bin/webhook/send")
    assert call["query"]["key"] == "KEY-123"
    assert call["json"] == {"msgtype": "text", "text": {"content": "通知：部署完成"}}


async def test_webhook_requires_key(mock_wecom: MockWeCom) -> None:
    api = make_api(mock_wecom, webhook_key="")
    try:
        with pytest.raises(WeComApiError, match="webhook_key"):
            await api.send_webhook_text("x")
    finally:
        await api.close()


def test_api_rejects_empty_credentials() -> None:
    with pytest.raises(WeComApiError, match="corp_id"):
        WeComApi(corp_id="", corp_secret="s")
    with pytest.raises(WeComApiError, match="corp_id"):
        WeComApi(corp_id="c", corp_secret="")


def test_token_ttl_constant_is_7200() -> None:
    """企业微信文档写的是 7200 秒。改了要同步改文档与注释。"""
    assert TOKEN_TTL_SECONDS == 7200


# --------------------------------------------------------------------------- #
# 7. adapter：回调服务
# --------------------------------------------------------------------------- #

BASE_CONFIG: dict[str, Any] = {
    "corp_id": OFFICIAL_CORP_ID,
    "corp_secret": "secret-abc",
    "agent_id": 1000002,
    "callback_token": OFFICIAL_TOKEN,
    "encoding_aes_key": OFFICIAL_AES_KEY,
    # port=0：让内核分配端口，测试之间不会互相抢。
    "bind": "127.0.0.1",
    "port": 0,
    "path": DEFAULT_PATH,
    "webhook_key": "",
    "command_prefix": "/",
}


def make_ctx(
    config: dict[str, Any], emitted: list[IncomingMessage]
) -> PluginContext:
    async def _emit(msg: IncomingMessage) -> None:
        emitted.append(msg)

    return PluginContext(
        config=config,
        logger=make_plugin_logger("wecom"),
        emit=_emit,
        plugin_name="wecom",
    )


def new_adapter(
    emitted: list[IncomingMessage], **cfg: Any
) -> WeComAdapter:
    """造一个已 attach 的适配器，配置用 ``BASE_CONFIG`` 打底。

    把 ``base_url`` 指向 mock 企业微信：真实 URL 在 ``start()`` 之后
    从 ``adapter._api`` 上替换，见 :func:`point_api_at`。
    """
    adapter = WeComAdapter()
    config = dict(BASE_CONFIG)
    config.update(cfg)
    adapter.attach(make_ctx(config, emitted))
    return adapter


def point_api_at(adapter: WeComAdapter, mock: MockWeCom) -> None:
    """把适配器内部的 api 指向 mock server。

    为什么不改 ``start()`` 签名：插件契约不允许给 ``start`` 加参数。
    这里直接替换私有字段，测试代码允许这么做（生产路径不碰）。
    """
    api = adapter._api
    assert api is not None
    api._base_url = mock.base_url


def callback_url(adapter: WeComAdapter) -> str:
    return f"http://127.0.0.1:{adapter._port}{adapter._path}"


async def post_callback(
    adapter: WeComAdapter,
    envelope: str,
    signature: str,
    *,
    timestamp: str = OFFICIAL_TIMESTAMP,
    nonce: str = OFFICIAL_NONCE,
) -> Any:
    """按企业微信的方式 POST 一条加密回调。"""
    return await _post(
        callback_url(adapter),
        envelope,
        signature,
        timestamp=timestamp,
        nonce=nonce,
    )


async def _post(
    url: str,
    body: str,
    signature: str,
    *,
    timestamp: str,
    nonce: str,
) -> Any:
    params = {
        "msg_signature": signature,
        "timestamp": timestamp,
        "nonce": nonce,
    }
    return await _request("POST", url, params=params, body=body)


async def _request(
    method: str,
    url: str,
    *,
    params: dict[str, str] | None = None,
    body: str | None = None,
) -> tuple[int, str]:
    """最小 HTTP 客户端，返回 ``(status, text)``。

    用 aiohttp 自己的 ClientSession（venv 里已有），不引额外依赖。
    """
    import aiohttp as _aiohttp

    async with _aiohttp.ClientSession() as session:
        async with session.request(
            method, url, params=params, data=body
        ) as resp:
            return resp.status, await resp.text()


async def test_start_and_stop_lifecycle() -> None:
    """17. start 起 HTTP 服务；stop 后端口释放（幂等）。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted)
    await adapter.start()
    try:
        assert adapter._started is True
        assert adapter._port != 0
        status, text = await _request("GET", f"http://127.0.0.1:{adapter._port}/healthz")
        assert status == 200
        assert json.loads(text)["plugin"] == "wecom"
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


async def test_verify_url_returns_plaintext_echo() -> None:
    """GET 验 URL：验签 + 解密 echostr，body 就是明文。"""
    adapter = new_adapter([])
    await adapter.start()
    try:
        crypto = WeComCrypto(OFFICIAL_TOKEN, OFFICIAL_AES_KEY, OFFICIAL_CORP_ID)
        echo_plain = "1616140317555161061"
        echostr = crypto.encrypt(echo_plain)
        sig = crypto.signature(OFFICIAL_TIMESTAMP, OFFICIAL_NONCE, echostr)
        status, text = await _request(
            "GET",
            callback_url(adapter),
            params={
                "msg_signature": sig,
                "timestamp": OFFICIAL_TIMESTAMP,
                "nonce": OFFICIAL_NONCE,
                "echostr": echostr,
            },
        )
    finally:
        await adapter.stop()

    assert status == 200
    assert text == echo_plain  # 原样返回，不加引号/换行


async def test_verify_url_rejects_bad_signature() -> None:
    adapter = new_adapter([])
    await adapter.start()
    try:
        status, _ = await _request(
            "GET",
            callback_url(adapter),
            params={
                "msg_signature": "0" * 40,
                "timestamp": OFFICIAL_TIMESTAMP,
                "nonce": OFFICIAL_NONCE,
                "echostr": "whatever",
            },
        )
    finally:
        await adapter.stop()
    assert status == 403


async def test_post_callback_emits_message() -> None:
    """18. 收到 POST → emit 出正确的 IncomingMessage。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted)
    await adapter.start()
    try:
        crypto = WeComCrypto(OFFICIAL_TOKEN, OFFICIAL_AES_KEY, OFFICIAL_CORP_ID)
        plain = build_plain_xml(content="下午三点开会", msg_id="9001")
        envelope, sig = build_encrypted_envelope(crypto, plain)
        status, body = await post_callback(adapter, envelope, sig)
        # emit 是后台 task：等它跑完
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert status == 200
    assert body == ""  # 立即应答空串
    assert len(emitted) == 1
    msg = emitted[0]
    assert msg.text == "下午三点开会"
    assert msg.user_id == "zhangsan"
    assert msg.channel_id == "zhangsan"
    assert msg.is_group is False
    assert msg.message_id == "9001"


async def test_post_callback_uses_official_vector() -> None:
    """用官方密文直接走一遍 POST：证明端到端（签名+解密+转换）都通。

    注意官方向量里的 ``AgentID`` 是 ``218``，所以这里必须把配置的
    ``agent_id`` 也设成 218——否则会被 AgentID 分流挡掉（那是正确行为，
    见 :func:`test_post_callback_agent_id_mismatch_drops`）。
    """
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted, agent_id=218)
    await adapter.start()
    try:
        envelope = (
            "<xml>"
            f"<ToUserName><![CDATA[{OFFICIAL_CORP_ID}]]></ToUserName>"
            f"<Encrypt><![CDATA[{OFFICIAL_ENCRYPT}]]></Encrypt>"
            "<AgentID><![CDATA[218]]></AgentID>"
            "</xml>"
        )
        status, _ = await post_callback(adapter, envelope, OFFICIAL_SIGNATURE)
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert status == 200
    assert len(emitted) == 1
    assert emitted[0].text == "hello"
    assert emitted[0].user_id == "mycreate"
    assert emitted[0].message_id == "4561255354251345929"


async def test_post_callback_agent_id_mismatch_drops() -> None:
    """AgentID 与配置不符 → 200 应答但不上交（多个应用共用一个回调 URL 时靠它分流）。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted, agent_id=1000002)
    await adapter.start()
    try:
        envelope = (
            "<xml>"
            f"<ToUserName><![CDATA[{OFFICIAL_CORP_ID}]]></ToUserName>"
            f"<Encrypt><![CDATA[{OFFICIAL_ENCRYPT}]]></Encrypt>"
            "<AgentID><![CDATA[218]]></AgentID>"
            "</xml>"
        )
        status, _ = await post_callback(adapter, envelope, OFFICIAL_SIGNATURE)
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()

    assert status == 200
    assert emitted == []


async def test_post_callback_rejects_bad_signature() -> None:
    adapter = new_adapter([])
    await adapter.start()
    try:
        crypto = WeComCrypto(OFFICIAL_TOKEN, OFFICIAL_AES_KEY, OFFICIAL_CORP_ID)
        envelope, _ = build_encrypted_envelope(crypto, build_plain_xml())
        status, _ = await post_callback(adapter, envelope, "0" * 40)
    finally:
        await adapter.stop()
    assert status == 403


async def test_post_callback_rejects_bad_xml() -> None:
    adapter = new_adapter([])
    await adapter.start()
    try:
        status, _ = await post_callback(adapter, "<<<not xml>>>", "x")
    finally:
        await adapter.stop()
    assert status == 400


async def test_post_callback_rejects_decrypt_failure() -> None:
    """签名对但密钥不对的密文：400（不能回 200，否则企业微信以为成功）。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted)
    await adapter.start()
    try:
        # 用**另一个** EncodingAESKey 加密：签名用我们的 token 算，所以能过验签，
        # 但解出来是乱码。
        other = WeComCrypto(OFFICIAL_TOKEN, "B" * 43, OFFICIAL_CORP_ID)
        envelope, _ = build_encrypted_envelope(other, build_plain_xml())
        encrypt = parse_callback_envelope(envelope)["encrypt"]
        crypto = WeComCrypto(OFFICIAL_TOKEN, OFFICIAL_AES_KEY, OFFICIAL_CORP_ID)
        sig = crypto.signature(OFFICIAL_TIMESTAMP, OFFICIAL_NONCE, encrypt)
        status, _ = await post_callback(adapter, envelope, sig)
    finally:
        await adapter.stop()
    assert status == 400
    assert emitted == []


async def test_post_callback_deduplicates_msg_id() -> None:
    """企业微信超时重试会推同一条多次：按 MsgId 去重。"""
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted)
    await adapter.start()
    try:
        crypto = WeComCrypto(OFFICIAL_TOKEN, OFFICIAL_AES_KEY, OFFICIAL_CORP_ID)
        plain = build_plain_xml(content="只该处理一次", msg_id="7777")
        envelope, sig = build_encrypted_envelope(crypto, plain)
        for _ in range(3):
            status, _ = await post_callback(adapter, envelope, sig)
            assert status == 200
        await asyncio.sleep(0.08)
    finally:
        await adapter.stop()
    assert len(emitted) == 1


async def test_post_callback_event_does_not_emit() -> None:
    emitted: list[IncomingMessage] = []
    adapter = new_adapter(emitted)
    await adapter.start()
    try:
        crypto = WeComCrypto(OFFICIAL_TOKEN, OFFICIAL_AES_KEY, OFFICIAL_CORP_ID)
        plain = build_plain_xml(msg_type="event", event="click", msg_id="")
        envelope, sig = build_encrypted_envelope(crypto, plain)
        status, _ = await post_callback(adapter, envelope, sig)
        await asyncio.sleep(0.05)
    finally:
        await adapter.stop()
    assert status == 200
    assert emitted == []


async def test_handler_is_not_blocked_by_slow_emit() -> None:
    """回调必须"先应答后处理"：emit 慢不能把 5 秒预算吃掉。

    这条是整个适配器最重要的行为约束。如果实现改成 ``await self.emit(msg)``
    再做应答，企业微信会超时重试，同一条消息被处理三次。
    """
    started = asyncio.Event()
    release = asyncio.Event()
    emitted: list[IncomingMessage] = []

    async def _slow_emit(msg: IncomingMessage) -> None:
        emitted.append(msg)
        started.set()
        await release.wait()

    adapter = WeComAdapter()
    adapter.attach(
        PluginContext(
            config=dict(BASE_CONFIG),
            logger=make_plugin_logger("wecom"),
            emit=_slow_emit,
            plugin_name="wecom",
        )
    )
    await adapter.start()
    try:
        crypto = WeComCrypto(OFFICIAL_TOKEN, OFFICIAL_AES_KEY, OFFICIAL_CORP_ID)
        envelope, sig = build_encrypted_envelope(
            crypto, build_plain_xml(content="慢一点", msg_id="slow-1")
        )
        # 若 handler 阻塞，这个 await 会一直挂着直到 release——用超时判它没阻塞。
        status, _ = await asyncio.wait_for(
            post_callback(adapter, envelope, sig), timeout=2.0
        )
        assert status == 200
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert emitted and emitted[0].text == "慢一点"
    finally:
        release.set()
        await asyncio.sleep(0.02)
        await adapter.stop()


async def test_post_without_start_returns_503() -> None:
    """未启动时 handler 不崩，回 503。"""
    adapter = new_adapter([])
    # 不 start，直接调 handler
    class _Req:
        query: dict[str, str] = {}

    # 走真实 handler 需要一个 request 对象；这里直接验证 _crypto 为 None 的分支
    assert adapter._crypto is None
    resp = await adapter._handle_message(_Req())  # type: ignore[arg-type]
    assert resp.status == 503


async def test_emit_exception_does_not_crash_handler() -> None:
    """emit 抛异常：handler 已经应答过，异常只会被记录。"""

    async def _boom(msg: IncomingMessage) -> None:
        raise RuntimeError("模拟大脑挂了")

    adapter = WeComAdapter()
    adapter.attach(
        PluginContext(
            config=dict(BASE_CONFIG),
            logger=make_plugin_logger("wecom"),
            emit=_boom,
            plugin_name="wecom",
        )
    )
    await adapter.start()
    try:
        crypto = WeComCrypto(OFFICIAL_TOKEN, OFFICIAL_AES_KEY, OFFICIAL_CORP_ID)
        envelope, sig = build_encrypted_envelope(
            crypto, build_plain_xml(content="会失败", msg_id="boom-1")
        )
        status, _ = await post_callback(adapter, envelope, sig)
        await asyncio.sleep(0.08)
    finally:
        await adapter.stop()
    assert status == 200


# --------------------------------------------------------------------------- #
# 8. adapter：发消息
# --------------------------------------------------------------------------- #


async def test_send_calls_api_with_userid(mock_wecom: MockWeCom) -> None:
    """19. send 调 api 正确：channel_id 当 touser，文本原样传。"""
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "TOK", "expires_in": 7200},
    )
    mock_wecom.on("/cgi-bin/message/send", {"errcode": 0, "msgid": "M9"})
    adapter = new_adapter([])
    await adapter.start()
    point_api_at(adapter, mock_wecom)
    try:
        await adapter.send(
            OutgoingMessage(channel_id="lisi", text="这是回复", is_group=False)
        )
    finally:
        await adapter.stop()

    call = next(c for c in mock_wecom.calls if c["path"] == "/cgi-bin/message/send")
    assert call["json"]["touser"] == "lisi"
    assert call["json"]["text"]["content"] == "这是回复"
    assert call["json"]["agentid"] == 1000002
    assert call["json"]["msgtype"] == "text"


async def test_send_before_start_raises() -> None:
    adapter = new_adapter([])
    with pytest.raises(AdapterError, match="未启动"):
        await adapter.send(OutgoingMessage(channel_id="u", text="x"))


async def test_send_empty_channel_raises(mock_wecom: MockWeCom) -> None:
    adapter = new_adapter([])
    await adapter.start()
    point_api_at(adapter, mock_wecom)
    try:
        with pytest.raises(AdapterError, match="channel_id"):
            await adapter.send(OutgoingMessage(channel_id="   ", text="x"))
    finally:
        await adapter.stop()


async def test_send_api_error_wrapped_as_adapter_error(mock_wecom: MockWeCom) -> None:
    """API 失败必须抛 AdapterError（框架靠它决定重试）。"""
    mock_wecom.on(
        "/cgi-bin/gettoken",
        {"errcode": 0, "access_token": "T", "expires_in": 7200},
    )
    mock_wecom.on(
        "/cgi-bin/message/send", {"errcode": 81013, "errmsg": "invalid user"}
    )
    adapter = new_adapter([])
    await adapter.start()
    point_api_at(adapter, mock_wecom)
    try:
        with pytest.raises(AdapterError, match="81013"):
            await adapter.send(OutgoingMessage(channel_id="nobody", text="x"))
    finally:
        await adapter.stop()


async def test_send_group_without_webhook_key_raises(mock_wecom: MockWeCom) -> None:
    """群回复但没配 webhook：明确报错，而不是静默丢弃。"""
    adapter = new_adapter([])
    await adapter.start()
    point_api_at(adapter, mock_wecom)
    try:
        with pytest.raises(AdapterError, match="webhook_key"):
            await adapter.send(
                OutgoingMessage(channel_id="chatid", text="x", is_group=True)
            )
    finally:
        await adapter.stop()


async def test_send_group_with_webhook_key(mock_wecom: MockWeCom) -> None:
    mock_wecom.on("/cgi-bin/webhook/send", {"errcode": 0, "errmsg": "ok"})
    adapter = new_adapter([], webhook_key="HOOK-KEY")
    await adapter.start()
    point_api_at(adapter, mock_wecom)
    try:
        await adapter.send(
            OutgoingMessage(channel_id="chatid", text="群里通知", is_group=True)
        )
    finally:
        await adapter.stop()

    call = next(c for c in mock_wecom.calls if c["path"] == "/cgi-bin/webhook/send")
    assert call["query"]["key"] == "HOOK-KEY"
    assert call["json"]["text"]["content"] == "群里通知"


# --------------------------------------------------------------------------- #
# 9. 清单与框架集成
# --------------------------------------------------------------------------- #


def test_manifest_matches_class() -> None:
    from pathlib import Path

    plugin_dir = (
        Path(__file__).resolve().parent.parent
        / "jarvis_adapter"
        / "builtin"
        / "wecom"
    )
    manifest = read_manifest(plugin_dir)

    assert manifest.name == "wecom"
    assert manifest.entry_module == "adapter"
    assert manifest.entry_attr == "WeComAdapter"
    assert manifest.name == WeComAdapter.name
    assert manifest.version == WeComAdapter.version
    assert set(manifest.schema) == {
        "corp_id",
        "corp_secret",
        "agent_id",
        "callback_token",
        "encoding_aes_key",
        "bind",
        "port",
        "path",
        "webhook_key",
        "command_prefix",
    }
    for key in ("corp_secret", "callback_token", "encoding_aes_key", "webhook_key"):
        assert manifest.schema[key].get("secret") is True, key
    assert manifest.schema["agent_id"]["required"] is True
    assert manifest.schema["port"]["default"] == 8890
    assert manifest.schema["path"]["default"] == DEFAULT_PATH
    assert manifest.schema["command_prefix"]["default"] == "/"


def test_framework_can_discover_builtin_wecom() -> None:
    """框架的目录扫描能认出这个插件（真实走一遍 plugin.toml + 动态导入）。

    注意与 QQ 插件相同：框架通过合成包 ``_JARVIS_plugin_wecom`` 加载，
    拿到的类对象与本文件静态 import 的不是同一个，所以断言名字而不是身份。
    """
    manager = PluginManager(include_entry_points=False)
    infos = manager.discover()
    info = next((i for i in infos if i.name == "wecom"), None)
    assert info is not None, [i.name for i in infos]
    assert info.source == "builtin"
    assert info.cls.name == "wecom"
    assert info.cls.version == "1.0.0"
    assert not getattr(info.cls, "__abstractmethods__", None)


def test_framework_can_load_with_valid_config() -> None:
    manager = PluginManager(include_entry_points=False)
    manager.discover()
    plugin = manager.load(
        "wecom",
        {
            "corp_id": OFFICIAL_CORP_ID,
            "corp_secret": "s",
            "agent_id": 1000002,
            "callback_token": OFFICIAL_TOKEN,
            "encoding_aes_key": OFFICIAL_AES_KEY,
        },
    )
    assert plugin.name == "wecom"
    assert plugin.ctx.config["port"] == 8890
    assert plugin.ctx.config["bind"] == "0.0.0.0"
    assert plugin.ctx.config["path"] == DEFAULT_PATH


def test_framework_rejects_missing_corp_secret() -> None:
    from jarvis_adapter.errors import ConfigError

    manager = PluginManager(include_entry_points=False)
    manager.discover()
    with pytest.raises(ConfigError, match="corp_secret"):
        manager.load(
            "wecom",
            {
                "corp_id": OFFICIAL_CORP_ID,
                "agent_id": 1000002,
                "callback_token": OFFICIAL_TOKEN,
                "encoding_aes_key": OFFICIAL_AES_KEY,
            },
        )
