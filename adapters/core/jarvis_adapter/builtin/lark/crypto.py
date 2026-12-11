"""飞书/Lark 回调的签名校验与 AES-256-CBC 解密。

为什么单独一个文件
------------------
飞书的回调协议和企微一样，是**唯一不能靠"读代码猜"的部分**：签名、AES、
填充、IV 位置、Encrypt Key 的推导四层串在一起，任何一层写错，现象都是
「飞书后台点保存，提示 URL 校验失败」，而飞书**不会告诉你哪一层错了**。
所以这里把算法完整实现、完整注释、完整测试。

协议复习（飞书开放平台《事件订阅 - 加密策略》）
----------------------------------------------
::

    Key     = SHA256(EncryptKey.encode("utf-8"))        # 32 字节，AES-256
    IV      = random(16B)                               # 随机，**拼在密文前面**
    密文    = AES-256-CBC-PKCS7(明文, Key, IV)
    传输值  = Base64(IV + 密文)

    X-Lark-Signature = SHA256(timestamp + nonce + EncryptKey + body) 的十六进制

要点逐条（每一条都踩过坑）
--------------------------
1. **Key 是 Encrypt Key 的 SHA256**，不是把 Encrypt Key 补齐/截断成 32 字节。
   用后者会得到"能加密但解不出来"，因为两边算出的 key 根本不同。
2. **IV 是随机的，并且随密文一起 base64**。这点和企业微信（IV = 密钥前 16
   字节）**完全不同**。照着企微代码改飞书，第一条就挂。
3. **填充是标准 PKCS#7 的 16 字节块**。企微用 32 字节块，飞书用 16——同样
   是"照抄企微会挂"的地方。
4. **签名里的 ``body`` 是原始请求体字符串**（未解析、未重新序列化）。所以
   验签必须在 ``request.text()`` 之后、``json.loads`` 之前做；先解析再
   ``json.dumps`` 会因为空格/键序不同而算出不同的签名。
5. **签名只有配了 Encrypt Key 才有**。没配时飞书不加密、不签名，body 就是
   明文 JSON。此时"校验签名"这件事本身不存在，不能把它当成攻击。

为什么不自己写 AES
------------------
AES 的侧信道、填充预言、S 盒优化都是坑；``cryptography`` 底层是 OpenSSL，
是 CPython 生态事实标准。本模块只负责"拼字节"和"校验"。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from jarvis_adapter.errors import AdapterError

#: AES-256 的密钥长度（SHA256 输出正好 32 字节）。
AES_KEY_BYTES = 32

#: AES 块大小 / PKCS#7 填充块大小。**飞书是 16，不是企微的 32**。
BLOCK_SIZE = 16

#: IV 长度。飞书把 IV 明文拼在密文前面。
IV_BYTES = 16


class CryptoError(AdapterError):
    """加解密/验签失败的根类。"""


class SignatureError(CryptoError):
    """``X-Lark-Signature`` 校验不通过：不是飞书发来的，或 body 被改过。"""


class DecryptError(CryptoError):
    """密文无法解出合法明文：base64 坏、长度坏、填充坏、不是 UTF-8。"""


class BodyError(CryptoError):
    """请求体不是合法 JSON / 不是 JSON 对象。"""


# --------------------------------------------------------------------------- #
# 签名
# --------------------------------------------------------------------------- #


def compute_signature(encrypt_key: str, timestamp: str, nonce: str, body: str) -> str:
    """按飞书规则算 ``X-Lark-Signature``。

    规则：``sha256(timestamp + nonce + encrypt_key + body)`` 的十六进制小写串。

    为什么是**直接拼接**而不是排序后拼接：飞书就是这么拼的（企微才是"排序
    后拼接"）。两者的差别不是风格问题——顺序不同算出的值一定不同，跟官方
    对不上就永远验不过。
    """
    raw = f"{timestamp}{nonce}{encrypt_key}{body}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# --------------------------------------------------------------------------- #
# 字节工具
# --------------------------------------------------------------------------- #


def _decode_base64(value: str, what: str) -> bytes:
    """严格 base64 解码。

    为什么 ``validate=True``：飞书发来的密文一定是规范 base64。放开校验会把
    "参数被截断"这种错误拖到 AES 解密阶段，报出来是"填充错误"，排查方向
    直接跑偏。
    """
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DecryptError(f"{what} 不是合法的 Base64: {exc}") from exc


def _pad(data: bytes) -> bytes:
    """按 16 字节块做 PKCS#7 填充。"""
    amount = BLOCK_SIZE - (len(data) % BLOCK_SIZE)
    return data + bytes([amount]) * amount


def _unpad(data: bytes) -> bytes:
    """校验并去掉 PKCS#7 填充。

    除了"填几个字节"之外还要校验**填充内容本身**：每个填充字节都必须等于
    填充长度。只信最后一个字节的话，密钥填错时解出来的随机尾部有 1/16 的
    概率被当成合法填充，于是"偶发的乱码消息"会变成极难复现的线上问题。
    """
    if not data:
        raise DecryptError("解密后为空，无法校验填充")
    pad = data[-1]
    if pad < 1 or pad > BLOCK_SIZE:
        raise DecryptError(
            f"PKCS#7 填充非法：最后一个字节是 {pad}，应在 1..{BLOCK_SIZE} 之间"
            f"（通常是 Encrypt Key 填错了）"
        )
    if len(data) < pad:
        raise DecryptError(f"PKCS#7 填充非法：填充长度 {pad} 大于数据长度 {len(data)}")
    if data[-pad:] != bytes([pad]) * pad:
        raise DecryptError(
            f"PKCS#7 填充非法：末尾 {pad} 个字节不全等于 {pad}"
            f"（密文被截断，或 Encrypt Key 不对）"
        )
    return data[:-pad]


# --------------------------------------------------------------------------- #
# 加解密器
# --------------------------------------------------------------------------- #


class LarkCrypto:
    """一套 (Encrypt Key, Verification Token) 的加解密器。

    参数
    ----
    encrypt_key:
        飞书后台「事件订阅 → Encrypt Key」里的值。**空串表示没有开启加密**，
        此时 :attr:`enabled` 为 ``False``，签名与解密都不可用（飞书也不会发
        这两样东西）。
    verification_token:
        飞书后台「事件订阅 → Verification Token」里的值。它出现在**明文**
        事件体的 ``header.token`` 里，用来挡掉"知道 URL 但不知道 token"的
        伪造请求。和 Encrypt Key 是两个不同的东西，别混。

    为什么允许 ``encrypt_key`` 为空
    -------------------------------
    飞书的加密是**可选**的：后台不填 Encrypt Key，事件就是明文 JSON、没有
    签名头。把"没开加密"当成配置错误会让一批只想先跑通的部署直接起不来，
    而它本身是合法的飞书配置。真正的强制点在 :meth:`verify_signature`：
    没开加密时调它就是配置错误（抛 :class:`CryptoError`），而不是静默放行。
    """

    __slots__ = ("_key", "_encrypt_key", "_verification_token")

    def __init__(self, encrypt_key: str = "", verification_token: str = "") -> None:
        if not isinstance(encrypt_key, str):
            raise CryptoError("encrypt_key 必须是字符串")
        if not isinstance(verification_token, str):
            raise CryptoError("verification_token 必须是字符串")
        key_text = encrypt_key.strip()
        self._encrypt_key = key_text
        self._verification_token = verification_token.strip()
        # 见模块注释第 1 条：Key = SHA256(EncryptKey)，不是补齐/截断。
        self._key = (
            hashlib.sha256(key_text.encode("utf-8")).digest() if key_text else b""
        )

    # -- 只读视图 ---------------------------------------------------------- #

    @property
    def enabled(self) -> bool:
        """是否配置了 Encrypt Key（= 飞书是否加密 + 签名）。"""
        return bool(self._key)

    @property
    def encrypt_key(self) -> str:
        """Encrypt Key 原文。参与签名计算，需要它。"""
        return self._encrypt_key

    # -- 签名 -------------------------------------------------------------- #

    def signature(self, timestamp: str, nonce: str, body: str) -> str:
        """用本实例的 Encrypt Key 算签名。"""
        if not self.enabled:
            raise CryptoError(
                "未配置 encrypt_key，飞书不会发送 X-Lark-Signature，无法验签"
            )
        return compute_signature(self._encrypt_key, timestamp, nonce, body)

    def verify_signature(
        self, signature: str, timestamp: str, nonce: str, body: str
    ) -> None:
        """校验签名，不通过就抛 :class:`SignatureError`。

        用 ``hmac.compare_digest`` 而不是 ``==``：签名比较是典型的"相等性即
        授权"检查，逐字节短路比较会泄漏前缀匹配长度。虽然攻击面很小，
        但这是零成本的正确写法。

        ``body`` 必须是**原始请求体**（见模块注释第 4 条）。
        """
        if not self.enabled:
            raise CryptoError(
                "未配置 encrypt_key，飞书不会发送 X-Lark-Signature，无法验签"
            )
        expected = self.signature(timestamp, nonce, body)
        provided = (signature or "").strip().lower()
        if not provided:
            raise SignatureError(
                "缺少 X-Lark-Signature 头。若飞书后台配了 Encrypt Key，"
                "请求一定会带这个头——没带说明中间有代理改写了请求，"
                "或者请求根本不是飞书发来的"
            )
        if not hmac.compare_digest(expected, provided):
            raise SignatureError(
                "X-Lark-Signature 校验失败：请核对 encrypt_key 是否与飞书"
                "后台「事件订阅 → Encrypt Key」一致，并确认验签用的是"
                "**原始请求体**（不能先 json.loads 再 dumps）"
            )

    def verify_token(self, token: str) -> None:
        """校验明文事件体里的 ``header.token``（= Verification Token）。

        为什么除了签名还要验它：签名只证明"请求体没被改、且对方知道
        Encrypt Key"。而 ``header.token`` 是**应用级**的绑定——同一套网关
        后面挂多个应用时，它能区分"这条事件到底是不是发给我的"。
        没配 ``verification_token`` 时跳过（配置可选）。
        """
        if not self._verification_token:
            return
        provided = (token or "").strip()
        if not provided:
            raise SignatureError(
                "事件体缺少 header.token（Verification Token），已拒绝"
            )
        if not hmac.compare_digest(self._verification_token, provided):
            raise SignatureError(
                "Verification Token 不匹配：这条事件不是发给本应用的"
                "（或飞书后台的 Verification Token 与本机配置不一致）"
            )

    # -- 解密 -------------------------------------------------------------- #

    def decrypt(self, encrypt: str) -> str:
        """解密 ``encrypt``（base64 的 ``IV + 密文``），返回明文 JSON 字符串。"""
        if not self.enabled:
            raise CryptoError("未配置 encrypt_key，无法解密（飞书也不会加密）")
        if not isinstance(encrypt, str) or not encrypt:
            raise DecryptError("encrypt 为空")

        raw = _decode_base64(encrypt.strip(), "encrypt")
        if len(raw) <= IV_BYTES:
            raise DecryptError(
                f"encrypt 解码后只有 {len(raw)} 字节，连 IV（{IV_BYTES} 字节）"
                f"都放不下，报文被截断"
            )
        # 见模块注释第 2 条：IV 在密文**前面**，随密文一起传。
        iv = raw[:IV_BYTES]
        cipher_bytes = raw[IV_BYTES:]
        if len(cipher_bytes) % BLOCK_SIZE != 0:
            raise DecryptError(
                f"密文长度 {len(cipher_bytes)} 不是 {BLOCK_SIZE} 的整数倍，"
                f"不是合法的 AES-CBC 密文"
            )

        decryptor = Cipher(algorithms.AES(self._key), modes.CBC(iv)).decryptor()
        plain = decryptor.update(cipher_bytes) + decryptor.finalize()

        try:
            return _unpad(plain).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DecryptError(f"明文不是合法 UTF-8（Encrypt Key 可能不对）: {exc}") from exc

    # -- 加密（测试造数据 / 本地回放工具用） -------------------------------- #

    def encrypt(self, plain: str) -> str:
        """加密明文，返回 base64 的 ``IV + 密文``。

        生产路径用不到（我们只收不发加密回调），但测试需要它造出"和飞书
        一模一样"的报文；离线验签工具也需要它做往返验证。
        """
        if not self.enabled:
            raise CryptoError("未配置 encrypt_key，无法加密")
        if not isinstance(plain, str):
            raise CryptoError(f"encrypt 只接受 str，收到 {type(plain).__name__}")
        iv = os.urandom(IV_BYTES)
        padded = _pad(plain.encode("utf-8"))
        encryptor = Cipher(algorithms.AES(self._key), modes.CBC(iv)).encryptor()
        out = encryptor.update(padded) + encryptor.finalize()
        return base64.b64encode(iv + out).decode("ascii")

    # -- 组合操作 ---------------------------------------------------------- #

    def decode_body(self, raw_body: str) -> dict[str, Any]:
        """把请求体解成 dict：有 ``encrypt`` 就解密，否则按明文 JSON 解析。

        这是适配器唯一需要调用的入口。为什么把"要不要解密"的判断放在这里
        而不是适配器里：适配器关心的是"事件"，不是"信封长什么样"。把它收在
        crypto 里，适配器的 handler 就只剩三段：验签 → 解信封 → 转消息。
        """
        if not isinstance(raw_body, str) or not raw_body.strip():
            raise BodyError("回调请求体为空")

        try:
            outer = json.loads(raw_body)
        except ValueError as exc:
            raise BodyError(f"回调请求体不是 JSON: {exc}") from exc
        if not isinstance(outer, dict):
            raise BodyError(
                f"回调请求体不是 JSON 对象，收到 {type(outer).__name__}"
            )

        encrypt = outer.get("encrypt")
        if not encrypt:
            # 没开加密：body 就是明文事件体。
            return outer
        if not isinstance(encrypt, str):
            raise BodyError("encrypt 字段必须是字符串")
        plain = self.decrypt(encrypt)
        try:
            payload = json.loads(plain)
        except ValueError as exc:
            raise BodyError(
                f"解密后的内容不是 JSON（Encrypt Key 对但内容坏了？）: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise BodyError(
                f"解密后的内容不是 JSON 对象，收到 {type(payload).__name__}"
            )
        return payload


__all__ = [
    "AES_KEY_BYTES",
    "BLOCK_SIZE",
    "BodyError",
    "CryptoError",
    "DecryptError",
    "IV_BYTES",
    "LarkCrypto",
    "SignatureError",
    "compute_signature",
]
