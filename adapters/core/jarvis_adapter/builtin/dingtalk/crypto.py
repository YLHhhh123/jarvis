"""钉钉回调消息的 AES 加解密与签名校验。

为什么单独一个文件
------------------
钉钉的回调协议和企微「长得像、细节不同」，而这些不同点恰好是最容易照抄错的
地方。把算法完整实现、完整注释、并用**官方文档给出的测试向量**验证一遍，
比读十遍文档可靠：现象永远是「回调一直验证不通过」，钉钉后台只回一句
``签名不匹配``，不给原因。

协议（钉钉《回调事件消息体加解密》）
------------------------------------
::

    AESKey  = Base64_Decode(EncodingAESKey + "=")   # 43 字符 → 32 字节
    IV      = AESKey[0:16]                          # 不是随机 IV
    密文    = Base64(AES-256-CBC-PKCS7(明文 pl, AESKey, IV))
    pl      = random(16B) + msg_len(4B, 网络序) + msg + $key

    signature = sha1("".join(sorted([token, timestamp, nonce, encrypt])))  # 十六进制小写

``$key`` 按应用类型填：企业内部应用 = corpId，企业定制应用 = customKey，
第三方企业应用 = suiteKey。**事件订阅**场景里官方示例用的是 appKey/ClientID。
本插件把它做成可配置的 ``owner_key``，空串表示不校验。

三条最容易写错的细节
--------------------
1. **EncodingAESKey 是 43 位**，补一个 ``=`` 之后才是合法 base64（44 字符）。
   直接对 43 位调用 ``b64decode`` 在部分实现里会静默截断，得到 31 字节的
   key，AES 初始化就失败；更糟的是某些库会「帮你补齐」，于是 key 错了但
   程序不报错，只有解密出来是乱码。所以这里长度、解码、字节数**三重校验**。
2. **IV 取密钥前 16 字节**。自己加密自己解能过，钉钉发来的解出来是乱码，
   99% 是这里用了随机 IV。
3. **签名对「参数值」排序**，不是对参数名排序，且拼接**无分隔符**。

和企微的区别（照抄企微会踩的坑）
--------------------------------
- 明文尾部是 ``$key``（appKey/corpId/suiteKey），语义随应用类型变；
- 回调 body 是 **JSON**（``{"encrypt": "..."}``），不是 XML；
- 签名参数叫 ``signature``（企微叫 ``msg_signature``），且**在 query 里**；
- 钉钉的「机器人接收消息」还有一条**明文**通道（HTTP header 里带
  ``timestamp`` / ``sign``，``sign = Base64(HMAC-SHA256(appSecret,
  timestamp + "\\n" + appSecret))``）。本模块顺手把它也实现了，见
  :func:`compute_header_sign`。

为什么不自己写 AES
------------------
填充预言、侧信道、S 盒优化都不是「顺手写一下」的量级。``cryptography``
底层是 OpenSSL，本模块只负责「拼字节」和「校验」。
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

#: PKCS#7 填充块大小。钉钉官方 Java 库（DingCallbackCrypto）按 **32 字节**对齐，
#: 不是 AES 的 16 字节块。加密必须按 32 对齐；解密只看最后一个字节，
#: 因此对 16 对齐的实现同样兼容（见 :func:`_unpad`）。
BLOCK_SIZE = 32

#: AESKey 固定 32 字节（AES-256）。
AES_KEY_BYTES = 32

#: EncodingAESKey 固定 43 个字符（base64 去掉一个 ``=`` 填充）。
ENCODING_AES_KEY_CHARS = 43

#: 明文头部固定长度：16 字节随机串 + 4 字节网络序长度。
HEADER_BYTES = 16 + 4

#: 明文随机串长度（官方：random(16B)）。
RANDOM_BYTES = 16


class CryptoError(AdapterError):
    """加解密/验签失败的根类。"""


class SignatureError(CryptoError):
    """``signature`` 校验不通过：不是钉钉发来的，或 body 被改过。"""


class DecryptError(CryptoError):
    """密文无法解出合法明文：base64 坏、长度坏、填充坏、owner_key 不匹配。"""


# --------------------------------------------------------------------------- #
# 密钥推导
# --------------------------------------------------------------------------- #


def aes_key_from_encoding_key(encoding_aes_key: str) -> bytes:
    """把 43 位 ``EncodingAESKey`` 推导成 32 字节 AESKey。

    这是整个协议里**最容易做错**的一步，所以单独成函数、单独测：
    ``AESKey = Base64_Decode(EncodingAESKey + "=")``。

    为什么必须补 ``=``：43 不是 4 的倍数，标准 base64 解码器要么报错
    （``validate=True`` 时），要么在宽松模式下把最后一组当残缺处理、
    静默丢掉几个字节。补一个填充位让它变成 44 字符，恰好解出 32 字节。

    为什么还要校验字节数：有些实现（尤其是自己拼的 base64 变体）会「帮忙」
    补齐到合法长度，于是 key 错了但程序不报错——症状是所有回调解密失败，
    日志里只有「填充非法」。多一行 ``len(key) != 32`` 的检查，能把错误
    定位到「密钥填错了」而不是「算法写错了」。
    """
    if not isinstance(encoding_aes_key, str):
        raise CryptoError(
            f"EncodingAESKey 必须是字符串，收到 {type(encoding_aes_key).__name__}"
        )
    text = encoding_aes_key.strip()
    if len(text) != ENCODING_AES_KEY_CHARS:
        raise CryptoError(
            f"EncodingAESKey 长度必须是 {ENCODING_AES_KEY_CHARS} 个字符，"
            f"收到 {len(text)} 个（钉钉开发者后台「数据加密密钥」自动生成的就是 43 位）"
        )
    try:
        # validate=True：钉钉后台生成的密钥一定是规范 base64 字符集。
        # 放开校验只会把「密钥填错」拖到 AES 解密阶段，报成「填充错误」。
        key = base64.b64decode(text + "=", validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CryptoError(f"EncodingAESKey 不是合法的 Base64: {exc}") from exc
    if len(key) != AES_KEY_BYTES:
        raise CryptoError(
            f"EncodingAESKey 解码后应为 {AES_KEY_BYTES} 字节，实际 {len(key)} 字节"
        )
    return key


# --------------------------------------------------------------------------- #
# 签名
# --------------------------------------------------------------------------- #


def compute_signature(
    token: str, timestamp: str, nonce: str, encrypt: str
) -> str:
    """按钉钉规则算 ``signature``：``sha1(sort(token, timestamp, nonce, encrypt))``。

    规则细节（差一个字节就全部验签失败）：

    - 排序对象是四个**参数值**本身，不是参数名；
    - 排序是字典序（``sorted`` 的默认行为，按 Unicode 码点）；
    - 拼接**无分隔符**，然后取 sha1 的十六进制小写串。

    为什么无分隔符不怕歧义：四个值里只有 ``encrypt`` 是变长的 base64，
    其余三个是定长/受控的；钉钉官方库就是这么拼的，跟着做才可比。
    """
    pieces = [str(token), str(timestamp), str(nonce), str(encrypt)]
    raw = "".join(sorted(pieces)).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()


def compute_header_sign(app_secret: str, timestamp: str) -> str:
    """算钉钉「机器人接收消息」明文通道的 HTTP header 签名 ``sign``。

    官方说明：``stringToSign = timestamp + "\\n" + appSecret``，用
    ``appSecret`` 作 HMAC-SHA256 的密钥，结果 base64 编码。

    注意这里的密钥**同时也是消息内容的一部分**——这是钉钉的设计，
    不是笔误。所以 ``appSecret`` 泄露等于签名可伪造，配置里必须标
    ``secret = true``。
    """
    if not isinstance(app_secret, str) or not app_secret:
        raise CryptoError("app_secret 不能为空：header 签名需要它")
    string_to_sign = f"{timestamp}\n{app_secret}".encode("utf-8")
    digest = hmac.new(
        app_secret.encode("utf-8"), string_to_sign, hashlib.sha256
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def verify_header_sign(
    app_secret: str, timestamp: str, sign: str, *, max_skew_seconds: int = 3600
) -> None:
    """校验明文通道的 header 签名，不通过抛 :class:`SignatureError`。

    为什么还要查时间窗：签名本身不含随机数，重放同一个 body 永远能过。
    钉钉官方要求「timestamp 与当前时间相差 1 小时以上即视为非法」，
    这条时间窗是唯一的防重放手段。
    """
    if not sign:
        raise SignatureError("缺少 sign 请求头：明文通道必须带签名")
    if not timestamp:
        raise SignatureError("缺少 timestamp 请求头")
    try:
        ts_seconds = int(timestamp) / 1000.0
    except (TypeError, ValueError) as exc:
        raise SignatureError(f"timestamp 不是合法数字: {timestamp!r}") from exc
    import time as _time

    if abs(_time.time() - ts_seconds) > max_skew_seconds:
        raise SignatureError(
            f"timestamp 偏差超过 {max_skew_seconds} 秒，判定为重放请求"
        )
    expected = compute_header_sign(app_secret, str(timestamp))
    if not hmac.compare_digest(expected, sign.strip()):
        raise SignatureError(
            "header sign 校验失败：请核对 app_secret 是否与开发者后台一致"
        )


# --------------------------------------------------------------------------- #
# 填充
# --------------------------------------------------------------------------- #


def _pad(data: bytes) -> bytes:
    """按 32 字节块做 PKCS#7 填充（与钉钉官方库一致）。"""
    amount = BLOCK_SIZE - (len(data) % BLOCK_SIZE)
    return data + bytes([amount]) * amount


def _unpad(data: bytes) -> bytes:
    """校验并去掉 PKCS#7 填充。

    为什么校验**每个**填充字节而不只看最后一个：密钥填错时解出来的尾部是
    随机字节，有约 1/32 的概率被当成合法填充，于是「偶发乱码消息」变成
    极难复现的线上问题。逐字节校验把这种概率压到接近 0。

    为什么接受 1..32 而不是只接受 1..16：钉钉官方库按 32 字节块填充，
    填充值可能是 17..32；而某些第三方实现按 16 字节块填充。两种都合法，
    只看最后一个字节的值域就能同时兼容。
    """
    if not data:
        raise DecryptError("密文解密后为空，无法校验填充")
    pad = data[-1]
    if pad < 1 or pad > BLOCK_SIZE:
        raise DecryptError(
            f"PKCS#7 填充非法：最后一个字节是 {pad}，应在 1..{BLOCK_SIZE}"
            f"（通常是 EncodingAESKey 填错了）"
        )
    if len(data) < pad:
        raise DecryptError(f"填充长度 {pad} 超过数据长度 {len(data)}")
    if data[-pad:] != bytes([pad]) * pad:
        raise DecryptError(
            f"PKCS#7 填充内容非法：末尾 {pad} 字节不全是 {pad}"
            f"（通常是 EncodingAESKey 或 owner_key 填错了）"
        )
    return data[:-pad]


# --------------------------------------------------------------------------- #
# 加解密器
# --------------------------------------------------------------------------- #


class DingTalkCrypto:
    """一套 (token, EncodingAESKey, owner_key) 的加解密器。

    参数
    ----
    token:
        开发者后台「签名 token」，参与 SHA1 签名。
    encoding_aes_key:
        开发者后台「数据加密密钥」，43 位。
    owner_key:
        明文尾部的 ``$key``。企业内部应用填 corpId，第三方应用填 suiteKey，
        事件订阅场景官方示例填 appKey/ClientID。**空串表示不校验**
        （排查阶段有用，生产环境应当填上：它是「这条报文是不是发给我们的」
        唯一凭据）。
    """

    __slots__ = ("_token", "_aes_key", "_owner_key")

    def __init__(
        self, token: str, encoding_aes_key: str, owner_key: str = ""
    ) -> None:
        if not isinstance(token, str) or not token:
            raise CryptoError("callback_token 不能为空：签名需要它")
        self._token = token
        # 密钥推导放在构造期：配置错的话启动就炸，而不是等第一条回调
        # 进来才发现（那时钉钉后台只会说"校验失败"）。
        self._aes_key = aes_key_from_encoding_key(encoding_aes_key)
        self._owner_key = owner_key or ""

    # -- 只读视图（测试与排障用） -------------------------------------- #

    @property
    def aes_key(self) -> bytes:
        """推导出的 32 字节 AESKey。**不要打日志**。"""
        return self._aes_key

    @property
    def iv(self) -> bytes:
        """AES-CBC 的 IV：密钥前 16 字节（协议规定，不是随机值）。"""
        return self._aes_key[:16]

    # -- 签名 ---------------------------------------------------------- #

    def signature(self, timestamp: str, nonce: str, encrypt: str) -> str:
        """用本实例的 token 算签名。"""
        return compute_signature(self._token, timestamp, nonce, encrypt)

    def verify_signature(
        self, signature: str, timestamp: str, nonce: str, encrypt: str
    ) -> None:
        """校验签名，不通过抛 :class:`SignatureError`。

        用 ``hmac.compare_digest`` 而不是 ``==``：签名比较是「相等性即授权」，
        逐字节短路比较会泄漏前缀匹配长度。零成本的正确写法。
        """
        if not encrypt:
            raise SignatureError("缺少 encrypt 参数，无法验签")
        expected = self.signature(timestamp, nonce, encrypt)
        provided = (signature or "").strip().lower()
        if not provided:
            raise SignatureError(
                "缺少 signature 参数：钉钉会在回调 URL 的 query 里带上它"
            )
        if not hmac.compare_digest(expected, provided):
            raise SignatureError(
                "signature 校验失败：请核对 callback_token 是否与开发者后台"
                "「签名 token」一致"
            )

    # -- 解密 ---------------------------------------------------------- #

    def decrypt(self, encrypt: str) -> str:
        """解密 ``encrypt``（base64 字符串），返回明文 msg（JSON 文本）。

        校验顺序刻意是「格式 → 填充 → 长度 → owner_key」：每往前一步都
        需要前一步成立，否则拿到的压根不是字节结构。
        """
        if not isinstance(encrypt, str) or not encrypt:
            raise DecryptError("encrypt 为空")
        try:
            cipher_bytes = base64.b64decode(encrypt.strip(), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise DecryptError(f"encrypt 不是合法的 Base64: {exc}") from exc
        if not cipher_bytes:
            raise DecryptError("encrypt 解码后为空")
        if len(cipher_bytes) % 16 != 0:
            raise DecryptError(
                f"encrypt 解码后长度 {len(cipher_bytes)} 不是 16 的整数倍，"
                f"不是合法的 AES-CBC 密文"
            )

        decryptor = Cipher(
            algorithms.AES(self._aes_key), modes.CBC(self.iv)
        ).decryptor()
        plain = decryptor.update(cipher_bytes) + decryptor.finalize()

        body = _unpad(plain)
        if len(body) < HEADER_BYTES:
            raise DecryptError(
                f"解密后长度 {len(body)} 小于最小头部 {HEADER_BYTES} 字节，密文不完整"
            )

        (msg_len,) = struct.unpack(">I", body[16:HEADER_BYTES])
        available = len(body) - HEADER_BYTES
        if msg_len > available:
            # 长度字段越界必须挡：不做的话 msg_len 可以指向缓冲区之外，
            # 后续切片会静默返回空串，表现为「消息内容丢了」。
            raise DecryptError(
                f"msg_len={msg_len} 超出可用长度 {available}：报文被截断或密钥不对"
            )

        msg_bytes = body[HEADER_BYTES : HEADER_BYTES + msg_len]
        tail = body[HEADER_BYTES + msg_len :]

        if self._owner_key:
            try:
                tail_text = tail.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise DecryptError(f"明文尾部不是合法 UTF-8: {exc}") from exc
            if tail_text != self._owner_key:
                raise DecryptError(
                    f"owner_key 不匹配：收到 {tail_text!r}，期望 {self._owner_key!r}。"
                    f"这条回调不是发给本应用的（owner_key 配错，或共用了回调 URL）"
                )

        try:
            return msg_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DecryptError(f"明文不是合法 UTF-8: {exc}") from exc

    def decrypt_any(self, encrypt: str) -> str:
        """只解密、不校验 owner_key。供排查工具用，生产路径请用 :meth:`decrypt`。"""
        saved = self._owner_key
        self._owner_key = ""
        try:
            return self.decrypt(encrypt)
        finally:
            self._owner_key = saved

    # -- 加密 ---------------------------------------------------------- #

    def encrypt(self, msg: str) -> str:
        """加密明文，返回 base64 字符串（被动回复 / 造测试数据用）。

        明文结构：``random(16) + msg_len(4, 网络序) + msg + owner_key``。
        """
        if not isinstance(msg, str):
            raise CryptoError(f"encrypt 只接受 str，收到 {type(msg).__name__}")
        msg_bytes = msg.encode("utf-8")
        if len(msg_bytes) > 0xFFFFFFFF:
            raise CryptoError("消息过长，msg_len 字段放不下")

        pl = (
            os.urandom(RANDOM_BYTES)
            + struct.pack(">I", len(msg_bytes))
            + msg_bytes
            + self._owner_key.encode("utf-8")
        )
        padded = _pad(pl)
        encryptor = Cipher(
            algorithms.AES(self._aes_key), modes.CBC(self.iv)
        ).encryptor()
        out = encryptor.update(padded) + encryptor.finalize()
        return base64.b64encode(out).decode("ascii")

    # -- 组合操作 ------------------------------------------------------ #

    def decrypt_envelope(
        self, signature: str, timestamp: str, nonce: str, encrypt: str
    ) -> str:
        """验签 + 解密，一步到位。

        为什么绑在一起：钉钉要求「验签通过且能解出明文」才算一条合法回调。
        分开调用很容易出现「验签过了但忘了解密」或反过来的写法，表现为
        偶发的明文处理错误——而错误现场离真正原因很远。
        """
        self.verify_signature(signature, timestamp, nonce, encrypt)
        return self.decrypt(encrypt)

    def encrypt_reply(self, msg: str, timestamp: str, nonce: str) -> dict[str, str]:
        """加密一条回复，返回钉钉要求的四个字段。

        用于「校验回调 URL」的应答：钉钉要求把 ``success`` 加密后按
        ``{msg_signature, encrypt, timeStamp, nonce}`` 的形式返回。
        """
        encrypt = self.encrypt(msg)
        return {
            "msg_signature": self.signature(timestamp, nonce, encrypt),
            "encrypt": encrypt,
            "timeStamp": str(timestamp),
            "nonce": str(nonce),
        }


__all__ = [
    "AES_KEY_BYTES",
    "BLOCK_SIZE",
    "CryptoError",
    "DecryptError",
    "DingTalkCrypto",
    "ENCODING_AES_KEY_CHARS",
    "HEADER_BYTES",
    "RANDOM_BYTES",
    "SignatureError",
    "aes_key_from_encoding_key",
    "compute_header_sign",
    "compute_signature",
    "verify_header_sign",
]
