"""企业微信回调消息的 AES 加解密与签名校验。

为什么单独一个文件
------------------
企业微信的回调协议是**唯一**不能靠"读代码猜"的部分：它把签名、AES、填充、
长度字段、receiveid 校验四层逻辑串在一起，任何一层写错，现象都是"回调
一直验证不通过"，而企业微信后台只会回一句 `回调URL验证失败`，不给原因。
所以这里把算法完整实现、完整注释、完整测试，复用官方的测试向量。

协议复习（企业微信《加解密方案说明》）
--------------------------------------
::

    AESKey  = Base64_Decode(EncodingAESKey + "=")      # 43 字符 → 32 字节
    IV      = AESKey[0:16]                             # 注意：不是随机 IV
    密文    = AES-256-CBC-PKCS7(明文 pl, AESKey, IV)
    pl      = rand(16B) + msg_len(4B, 网络序) + msg + receiveid

    msg_signature = sha1(sorted([token, timestamp, nonce, msg_encrypt]) 拼接)

要点逐条
--------
1. **IV 取密钥前 16 字节**，不是随机的。很多实现踩这个坑，表现为"自己加密
   自己解能过、企业微信的报文解出来是乱码"。
2. **填充块大小是 32 字节**（官方库 ``PKCS7Encoder.block_size = 32``），
   比 AES 的 16 字节块更大。加密时要按 32 对齐；解密时只依赖最后一个字节
   的填充值，因此对 16 对齐的实现也兼容。
3. **签名对"参数值"排序，不对"参数名"排序**。排序对象是
   ``[token, timestamp, nonce, msg_encrypt]`` 四个字符串本身。
4. **receiveid 在应用回调里就是 corpid**。不匹配说明这条报文不是发给本企业
   的（多应用共用回调 URL、或密钥填错了），必须拒绝而不是"解出来就用"。

为什么不自己写 AES
------------------
AES 实现的侧信道、填充预言攻击、S 盒优化都是坑；``cryptography`` 底层是
OpenSSL，且是 CPython 生态事实标准。本模块只负责"拼字节"和"校验"。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import struct

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from jarvis_adapter.errors import AdapterError

#: PKCS#7 填充块大小。官方库按 32 字节填充（不是 AES 的 16 字节块）。
BLOCK_SIZE = 32

#: AESKey 固定 32 字节（AES-256）。
AES_KEY_BYTES = 32

#: EncodingAESKey 固定 43 个字符（base64 去掉一个 ``=`` 填充）。
ENCODING_AES_KEY_CHARS = 43

#: 明文头部固定长度：16 字节随机串 + 4 字节网络序长度。
HEADER_BYTES = 16 + 4


class CryptoError(AdapterError):
    """加解密/验签失败的根类。"""


class SignatureError(CryptoError):
    """``msg_signature`` 校验不通过：不是企业微信发来的，或 body 被改过。"""


class DecryptError(CryptoError):
    """密文无法解出合法明文：base64 坏、长度坏、填充坏、receiveid 不匹配。"""


# --------------------------------------------------------------------------- #
# 签名
# --------------------------------------------------------------------------- #


def compute_signature(
    token: str, timestamp: str, nonce: str, encrypt: str
) -> str:
    """按企业微信规则算 ``msg_signature``。

    规则：把 ``token`` / ``timestamp`` / ``nonce`` / ``encrypt`` 四个**值**按
    字典序升序排序，直接拼接（无分隔符），取 sha1 的十六进制小写串。

    为什么无分隔符也不怕歧义：四个值里只有 ``encrypt`` 是变长的 base64，
    其余三个是定长/受控的；企业微信自己的实现就是这么拼的，跟着做才可比。
    """
    pieces = [str(token), str(timestamp), str(nonce), str(encrypt)]
    raw = "".join(sorted(pieces)).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()


def _decode_base64(value: str, what: str) -> bytes:
    """严格 base64 解码。

    为什么 ``validate=True``：企业微信发来的密文一定是规范 base64。放开校验
    会把"参数被截断"这种错误拖到 AES 解密阶段，报出来是"填充错误"，
    排查方向直接跑偏。
    """
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DecryptError(f"{what} 不是合法的 Base64: {exc}") from exc


def _pad(data: bytes) -> bytes:
    """按 32 字节块做 PKCS#7 填充（与官方库一致）。"""
    amount = BLOCK_SIZE - (len(data) % BLOCK_SIZE)
    return data + bytes([amount]) * amount


def _unpad(data: bytes) -> bytes:
    """校验并去掉 PKCS#7 填充。

    除了"填几个字节"之外还要校验**填充内容本身**：每个填充字节都必须等于
    填充长度。只信最后一个字节的话，密钥填错时解出来的随机尾部有 1/32 的
    概率被当成合法填充，于是"偶发的乱码消息"会变成极难复现的线上问题。
    """
    if not data:
        raise DecryptError("密文解密后为空，无法校验填充")
    pad = data[-1]
    if pad < 1 or pad > BLOCK_SIZE:
        raise DecryptError(
            f"PKCS#7 填充非法：最后一个字节是 {pad}，应在 1..{BLOCK_SIZE} 之间"
            f"（通常是 EncodingAESKey 或 corp_id 填错了）"
        )
    if len(data) < pad:
        raise DecryptError(f"PKCS#7 填充非法：填充长度 {pad} 大于数据长度 {len(data)}")
    tail = data[-pad:]
    if tail != bytes([pad]) * pad:
        raise DecryptError(
            f"PKCS#7 填充非法：末尾 {pad} 个字节不全等于 {pad}（密文或密钥不对）"
        )
    return data[:-pad]


class WeComCrypto:
    """一套 (token, EncodingAESKey, receiveid) 的加解密器。

    参数
    ----
    token:
        企业微信后台「接收消息服务器配置」里填的 Token，参与签名。
    encoding_aes_key:
        同一处的 EncodingAESKey，43 个字符。
    receive_id:
        期望的 receiveid。应用回调场景就是 **corpid**；第三方应用是 suiteid；
        个人主体第三方应用是空串（此时跳过校验）。
    """

    __slots__ = ("_token", "_aes_key", "_receive_id")

    def __init__(
        self,
        token: str,
        encoding_aes_key: str,
        receive_id: str = "",
    ) -> None:
        if not isinstance(token, str) or not token:
            raise CryptoError("callback_token 不能为空：签名需要它")
        if not isinstance(encoding_aes_key, str):
            raise CryptoError("encoding_aes_key 必须是字符串")
        key_text = encoding_aes_key.strip()
        if len(key_text) != ENCODING_AES_KEY_CHARS:
            raise CryptoError(
                f"encoding_aes_key 长度必须是 {ENCODING_AES_KEY_CHARS} 个字符，"
                f"收到 {len(key_text)} 个（企业微信后台生成的 EncodingAESKey 就是 43 位）"
            )
        key = _decode_base64(key_text + "=", "encoding_aes_key")
        if len(key) != AES_KEY_BYTES:
            raise CryptoError(
                f"encoding_aes_key 解码后应为 {AES_KEY_BYTES} 字节，"
                f"实际 {len(key)} 字节"
            )
        self._token = token
        self._aes_key = key
        self._receive_id = receive_id or ""

    # -- 签名 ---------------------------------------------------------- #

    def signature(self, timestamp: str, nonce: str, encrypt: str) -> str:
        """用本实例的 token 算签名。"""
        return compute_signature(self._token, timestamp, nonce, encrypt)

    def verify_signature(
        self, msg_signature: str, timestamp: str, nonce: str, encrypt: str
    ) -> None:
        """校验签名，不通过就抛 :class:`SignatureError`。

        用 ``hmac.compare_digest`` 而不是 ``==``：签名比较是典型的"相等性即
        授权"检查，逐字节短路比较会泄漏前缀匹配长度。虽然攻击面很小，
        但这是零成本的正确写法。
        """
        expected = self.signature(timestamp, nonce, encrypt)
        provided = (msg_signature or "").strip().lower()
        if not provided:
            raise SignatureError("缺少 msg_signature 参数")
        if not hmac.compare_digest(expected, provided):
            raise SignatureError(
                "msg_signature 校验失败：请核对 callback_token 是否与企业微信"
                "后台「接收消息服务器配置」里的 Token 一致"
            )

    # -- 解密 ---------------------------------------------------------- #

    def decrypt(self, encrypt: str) -> str:
        """解密 ``Encrypt``（base64 字符串），返回明文 msg。

        校验顺序刻意是「格式 → 填充 → 长度 → receiveid」：
        每往前一步都需要前一步成立，否则得到的压根不是字节结构。
        """
        if not isinstance(encrypt, str) or not encrypt:
            raise DecryptError("Encrypt 为空")

        cipher_bytes = _decode_base64(encrypt.strip(), "Encrypt")
        if len(cipher_bytes) == 0:
            raise DecryptError("Encrypt 解码后为空")
        if len(cipher_bytes) % 16 != 0:
            raise DecryptError(
                f"Encrypt 解码后长度 {len(cipher_bytes)} 不是 16 的整数倍，"
                f"不是合法的 AES-CBC 密文"
            )

        # IV 固定取密钥前 16 字节 —— 这是企业微信协议，不是"随便选"的。
        iv = self._aes_key[:16]
        decryptor = Cipher(
            algorithms.AES(self._aes_key), modes.CBC(iv)
        ).decryptor()
        plain = decryptor.update(cipher_bytes) + decryptor.finalize()

        body = _unpad(plain)
        if len(body) < HEADER_BYTES:
            raise DecryptError(
                f"解密后长度 {len(body)} 小于最小头部 {HEADER_BYTES} 字节，"
                f"密文不完整"
            )

        (msg_len,) = struct.unpack(">I", body[16:HEADER_BYTES])
        available = len(body) - HEADER_BYTES
        if msg_len > available:
            # 这里是"长度字段越界"的核心校验：不做的话 msg_len 可以指向
            # 缓冲区之外，后续切片会静默返回空串，表现为"消息内容丢了"。
            raise DecryptError(
                f"msg_len={msg_len} 超出可用长度 {available}：报文被截断或密钥不对"
            )

        msg_bytes = body[HEADER_BYTES : HEADER_BYTES + msg_len]
        receive_id = body[HEADER_BYTES + msg_len :]

        if self._receive_id:
            try:
                recv_text = receive_id.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise DecryptError(f"receiveid 不是合法 UTF-8: {exc}") from exc
            if recv_text != self._receive_id:
                raise DecryptError(
                    f"receiveid 不匹配：收到 {recv_text!r}，期望 {self._receive_id!r}。"
                    f"这条回调不是发给本企业的（corp_id 配错，或共用了别人的回调 URL）"
                )

        try:
            return msg_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DecryptError(f"明文不是合法 UTF-8: {exc}") from exc

    def decrypt_any(self, encrypt: str) -> str:
        """只解密、不校验 receiveid。供排查工具使用，生产路径请用 :meth:`decrypt`。"""
        saved = self._receive_id
        self._receive_id = ""
        try:
            return self.decrypt(encrypt)
        finally:
            self._receive_id = saved

    # -- 加密 ---------------------------------------------------------- #

    def encrypt(self, msg: str) -> str:
        """加密明文，返回 base64 字符串（被动回复 / 测试造数据用）。

        明文结构：``random(16) + msg_len(4, 网络序) + msg + receiveid``。
        """
        if not isinstance(msg, str):
            raise CryptoError(f"encrypt 只接受 str，收到 {type(msg).__name__}")
        msg_bytes = msg.encode("utf-8")
        if len(msg_bytes) > 0xFFFFFFFF:
            raise CryptoError("消息过长，msg_len 字段放不下")

        pl = (
            os.urandom(16)
            + struct.pack(">I", len(msg_bytes))
            + msg_bytes
            + self._receive_id.encode("utf-8")
        )
        padded = _pad(pl)
        iv = self._aes_key[:16]
        encryptor = Cipher(
            algorithms.AES(self._aes_key), modes.CBC(iv)
        ).encryptor()
        out = encryptor.update(padded) + encryptor.finalize()
        return base64.b64encode(out).decode("ascii")

    # -- 组合操作 ------------------------------------------------------ #

    def verify_url(
        self, msg_signature: str, timestamp: str, nonce: str, echostr: str
    ) -> str:
        """URL 验证：验签 + 解密 ``echostr``，返回要原样回给企业微信的明文。

        为什么这两步绑定在一起：企业微信要求"验签通过且能解出明文"才算配置
        成功。分开调用容易出现"验签过了但忘了解密"的写法，回调 URL 就永远
        验证不通过。
        """
        self.verify_signature(msg_signature, timestamp, nonce, echostr)
        return self.decrypt(echostr)


__all__ = [
    "AES_KEY_BYTES",
    "BLOCK_SIZE",
    "CryptoError",
    "DecryptError",
    "ENCODING_AES_KEY_CHARS",
    "SignatureError",
    "WeComCrypto",
    "compute_signature",
]
