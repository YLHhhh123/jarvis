"""iLink 媒体加解密：AES-128-ECB + PKCS#7。

为什么单独一个文件
-----------------
iLink 的**请求层没有加密**（没有签名、没有 HMAC、没有设备指纹），
唯一有密码学的地方是**媒体层**：图片 / 语音 / 视频 / 文件都是
「客户端自己生成 16 字节 AES 密钥 → 用它加密 → 把密钥随报文传出去」。

所以本模块只回答一个问题：**这 16 字节密钥和密文怎么对上。**

算法（逐条对齐 AstrBot ``weixin_oc_client.py``，不改一个字）
-----------------------------------------------------------
::

    key       = 16 字节原始密钥（AES-128）
    mode      = ECB          ← 没有 IV。这是确定性加密，同一明文永远同一密文
    padding   = PKCS#7，块大小 16
    密文大小  = size + (16 - size % 16 or 16)      # 整除时也要补满一整块

AstrBot 的做法（``pkcs7_pad`` / ``pkcs7_unpad`` / ``aes_padded_size``）::

    def aes_padded_size(size):
        return size + (16 - (size % 16) or 16)

    def pkcs7_pad(data, block_size=16):
        pad_len = block_size - (len(data) % block_size)
        if pad_len == 0:
            pad_len = block_size
        return data + bytes([pad_len]) * pad_len

    cipher = AES.new(key, AES.MODE_ECB)
    encrypted = cipher.encrypt(pkcs7_pad(raw))      # 上传
    plain     = pkcs7_unpad(cipher.decrypt(ciphertext))   # 下载

**注意 ECB 没有 IV。** 如果照抄别处的 CBC 习惯加一个 IV，现象是
「自己加密自己解能过，微信端收到图片打不开」。

密钥编码：两种都要认，发送只用一种
---------------------------------
接收侧（``parseAesKey`` 的等价物）必须兼容两种 base64 内容：

1. ``base64(16 字节原始密钥)``     —— 图片走这条
2. ``base64(32 个 ASCII 十六进制字符)`` —— 文件 / 语音 / 视频走这条

发送侧**只能发第 2 种**（AstrBot 的 ``_prepare_media_item`` 做的是
``base64.b64encode(aes_key_hex.encode())``，即把 32 个 hex 字符再 base64）。
选错了的现象是「对方收到图片打不开」，且服务端不报错——所以
:func:`encode_key_for_wire` 把这件事固定成唯一出口。

入站图片还有一条额外路径：``image_item.aeskey`` 是 **32 位 hex 明文字符串**，
AstrBot 会先 ``bytes.fromhex`` 再用 ``base64`` 包成上面第 1 种形状，
统一交给同一个解析函数。:func:`normalize_image_aeskey` 做这件事。

为什么用 ``cryptography`` 而不是 ``pycryptodome``
------------------------------------------------
1. **框架已经依赖它**：``requirements.txt`` 里写着
   ``cryptography>=42.0``（企业微信插件在用），装 iLink 插件不增加任何
   新的安装面。AstrBot 用 ``pycryptodome`` 是因为它自己的依赖树里本来就有。
2. 底层是 OpenSSL，是 CPython 生态的事实标准；``pycryptodome`` 是纯 Python
   风格的独立实现，两者在 ECB+PKCS#7 这种最基础的模式上结果完全一致
   （见单测里的固定向量），换库不影响互通。
3. 本模块把 AES 调用收敛到 :func:`aes_ecb_encrypt` / :func:`aes_ecb_decrypt`
   两个函数里，将来要换库只改这两处。

与 AstrBot 的唯一差异：**卸载填充变严格**
----------------------------------------
AstrBot 的 ``pkcs7_unpad`` 在填充非法时**原样返回数据**（宽进）。这里改成
抛 :class:`PaddingError`：填充坏说明密钥错或密文被截断，继续把脏字节当
明文交给下游，只会变成「图片是花的」这种更难查的现象。宽进的那份代码在
AstrBot 里是为了兼容某些边界报文，我们这边没有历史包袱，早点炸更好。
"""

from __future__ import annotations

import base64
import binascii

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from jarvis_adapter.errors import AdapterError

#: AES 块大小，也是 PKCS#7 的填充块大小。
BLOCK_SIZE = 16

#: 媒体密钥固定 16 字节（AES-128）。iLink 不用 AES-256。
KEY_BYTES = 16

#: 十六进制形态的密钥字符串长度（16 字节 → 32 个字符）。
KEY_HEX_CHARS = KEY_BYTES * 2


class MediaCryptoError(AdapterError):
    """媒体加解密失败的根类。"""


class KeyError_(MediaCryptoError, ValueError):
    """密钥格式不对（长度错、不是合法 base64、不是合法 hex）。"""


class PaddingError(MediaCryptoError, ValueError):
    """PKCS#7 填充非法：密钥错、密文被截断，或根本不是密文。"""


# --------------------------------------------------------------------------- #
# 填充
# --------------------------------------------------------------------------- #


def padded_size(size: int) -> int:
    """AES-128-ECB + PKCS#7 之后的密文长度。

    与 AstrBot ``aes_padded_size`` 逐字一致::

        size + (16 - (size % 16) or 16)

    两个容易写错的地方：

    - **整除时也要补满一整块**（16 字节 → 32）。写成 ``size + (16 - size % 16)``
      会让 16 字节的明文算出 16，与真实密文差一个块，服务端按 ``filesize``
      校验时会拒。
    - ``size=0`` 也要得到 16（空文件同样要补一块）。
    """
    if not isinstance(size, int) or isinstance(size, bool):
        raise TypeError(f"padded_size 需要 int，收到 {type(size).__name__}")
    if size < 0:
        raise ValueError(f"padded_size 不接受负数: {size}")
    return size + (BLOCK_SIZE - (size % BLOCK_SIZE) or BLOCK_SIZE)


def pkcs7_pad(data: bytes, block_size: int = BLOCK_SIZE) -> bytes:
    """PKCS#7 填充：补 ``pad_len`` 个值为 ``pad_len`` 的字节。

    ``pad_len`` 的取值范围是 ``1..block_size``——**永远补**，整除时补满一块。
    这是 PKCS#7 与「补零」的关键区别：补零无法区分「末尾本来就有 0x00」
    和「补出来的 0x00」，PKCS#7 靠「最后 N 个字节都等于 N」自证。
    """
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError(f"pkcs7_pad 需要 bytes，收到 {type(data).__name__}")
    if block_size <= 0 or block_size > 255:
        raise ValueError(f"block_size 必须在 1..255，收到 {block_size}")
    pad_len = block_size - (len(data) % block_size)
    if pad_len == 0:  # 理论上不会进这里，保留以防 block_size 被改成非 16
        pad_len = block_size
    return bytes(data) + bytes([pad_len]) * pad_len


def pkcs7_unpad(data: bytes, block_size: int = BLOCK_SIZE) -> bytes:
    """PKCS#7 去填充。**严格模式**：填充非法就抛 :class:`PaddingError`。

    校验三件事，任何一条不满足都是「这不是我们的密文」：

    1. 密文非空、长度是块的整数倍（ECB 解出来的结果必然如此，不满足说明
       传进来的根本不是密文）；
    2. 末字节 ``pad_len`` 落在 ``1..block_size``；
    3. 末尾 ``pad_len`` 个字节**全部**等于 ``pad_len``。

    第 3 条是真正的完整性检查：随机密文有 ``1/256`` 的概率让第 2 条通过，
    但同时满足第 3 条的概率随 ``pad_len`` 指数下降（16 字节全同 =
    ``256^-15``）。所以「解出来能过 unpad」基本可以证明密钥是对的。
    """
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError(f"pkcs7_unpad 需要 bytes，收到 {type(data).__name__}")
    raw = bytes(data)
    if not raw:
        raise PaddingError("密文为空，无法去填充")
    if len(raw) % block_size != 0:
        raise PaddingError(
            f"密文长度 {len(raw)} 不是 {block_size} 的整数倍："
            f"不是 AES-ECB 密文，或传输中被截断"
        )
    pad_len = raw[-1]
    if pad_len < 1 or pad_len > block_size:
        raise PaddingError(
            f"PKCS#7 填充字节非法: {pad_len}（合法范围 1..{block_size}）；"
            f"密钥不对或密文损坏"
        )
    if raw[-pad_len:] != bytes([pad_len]) * pad_len:
        raise PaddingError(
            f"PKCS#7 填充内容不一致（末 {pad_len} 字节不全是 {pad_len}）；"
            f"密钥不对或密文损坏"
        )
    return raw[:-pad_len]


# --------------------------------------------------------------------------- #
# AES-128-ECB
# --------------------------------------------------------------------------- #


def _check_key(key: bytes) -> bytes:
    """密钥必须是 16 字节。

    iLink 全链路用 AES-128；传 32 字节进来会变成 AES-256，密文长度虽然一样，
    但解出来是乱码。早点报错比事后查「图片是花的」便宜。
    """
    if not isinstance(key, (bytes, bytearray)):
        raise KeyError_(
            f"AES 密钥必须是 bytes，收到 {type(key).__name__}；"
            f"十六进制字符串请先 bytes.fromhex()"
        )
    raw = bytes(key)
    if len(raw) != KEY_BYTES:
        raise KeyError_(
            f"AES 密钥必须 {KEY_BYTES} 字节（AES-128），收到 {len(raw)} 字节"
        )
    return raw


def aes_ecb_encrypt(data: bytes, key: bytes) -> bytes:
    """AES-128-ECB + PKCS#7 加密。返回密文（长度 = :func:`padded_size`）。"""
    raw_key = _check_key(key)
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError(f"待加密数据必须是 bytes，收到 {type(data).__name__}")
    padded = pkcs7_pad(data)
    encryptor = Cipher(algorithms.AES(raw_key), modes.ECB()).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def aes_ecb_decrypt(data: bytes, key: bytes) -> bytes:
    """AES-128-ECB 解密 + PKCS#7 去填充。填充非法抛 :class:`PaddingError`。"""
    raw_key = _check_key(key)
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError(f"密文必须是 bytes，收到 {type(data).__name__}")
    ciphertext = bytes(data)
    if len(ciphertext) % BLOCK_SIZE != 0:
        raise PaddingError(
            f"密文长度 {len(ciphertext)} 不是 {BLOCK_SIZE} 的整数倍"
        )
    decryptor = Cipher(algorithms.AES(raw_key), modes.ECB()).decryptor()
    return pkcs7_unpad(decryptor.update(ciphertext) + decryptor.finalize())


# --------------------------------------------------------------------------- #
# 密钥编码
# --------------------------------------------------------------------------- #


def _b64decode_lenient(value: str) -> bytes:
    """base64 解码，自动补齐 ``=``。

    微信下发的 base64 有时省掉尾部填充（例如 URL 场景），
    ``base64.b64decode`` 严格模式会抛 ``binascii.Error``。补到 4 的倍数即可。
    """
    normalized = value.strip()
    if not normalized:
        raise KeyError_("媒体密钥为空")
    padded = normalized + "=" * (-len(normalized) % 4)
    try:
        return base64.b64decode(padded, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise KeyError_(f"媒体密钥不是合法 base64: {value[:32]!r}") from exc


def decode_media_aes_key(value: str) -> bytes:
    """把报文字段里的 ``aes_key`` / ``aeskey`` 解成 16 字节原始密钥。

    兼容两种形状（对齐 AstrBot ``parse_media_aes_key``）：

    ==========================  ==============================  ============
    报文字段                     解码后                          结果
    ==========================  ==============================  ============
    ``base64(16 raw bytes)``    16 字节二进制                  → 原样
    ``base64("32 hex chars")``  32 个 ASCII hex 字符            → ``fromhex``
    其它                        —                               抛 KeyError_
    ==========================  ==============================  ============

    为什么不能「先试 16 字节、失败再试 hex」而要先判断长度：两种形状的
    base64 长度不同（``24`` 与 ``44`` 字符），先看长度最快也最不容易误判。
    """
    if not isinstance(value, str):
        raise KeyError_(
            f"媒体密钥必须是字符串，收到 {type(value).__name__}"
        )
    decoded = _b64decode_lenient(value)

    if len(decoded) == KEY_BYTES:
        # 形状 1：base64(16 字节原始密钥)。图片走这条。
        return decoded

    if len(decoded) == KEY_HEX_CHARS:
        # 形状 2：base64(32 个 hex 字符)。文件 / 语音 / 视频走这条。
        try:
            text = decoded.decode("ascii")
        except UnicodeDecodeError as exc:
            raise KeyError_(
                f"媒体密钥解码后 {len(decoded)} 字节但含非 ASCII 内容，"
                f"既不是原始密钥也不是 hex 字符串"
            ) from exc
        try:
            return bytes.fromhex(text)
        except ValueError as exc:
            raise KeyError_(
                f"媒体密钥形如 32 字符但不是合法十六进制: {text!r}"
            ) from exc

    raise KeyError_(
        f"媒体密钥解码后 {len(decoded)} 字节，既不是 {KEY_BYTES}（原始密钥）"
        f"也不是 {KEY_HEX_CHARS}（hex 字符串）"
    )


def encode_key_for_wire(key: bytes) -> str:
    """把 16 字节密钥编码成**发送侧**的 ``media.aes_key``。

    **固定为** ``base64(32 个 hex 字符)``——这就是 AstrBot
    ``base64.b64encode(aes_key_hex.encode("utf-8"))`` 的结果::

        key = b"\\x00" * 16
        hex_str   = "00000000000000000000000000000000"      # 32 字符
        wire      = base64("000...")  = "MDAwMDAw..."       # 44 字符

    接收侧两种都认，但发送侧只有这一种被真实客户端验证过。
    发成 ``base64(16 raw bytes)`` 的现象是「对方收到图片打不开」，
    而且服务端返回成功——所以这里只留一个出口。
    """
    raw_key = _check_key(key)
    return base64.b64encode(raw_key.hex().encode("ascii")).decode("ascii")


def normalize_image_aeskey(aeskey_hex: str) -> str:
    """把入站图片的 ``image_item.aeskey``（32 位 hex 明文）规范成 base64 形态。

    AstrBot 的做法::

        aes_key_value = base64.b64encode(bytes.fromhex(image_aes_key)).decode()

    也就是把 hex 字符串**先还原成 16 字节**，再用 ``base64(16 raw bytes)``
    的形状交给统一解析函数。这样图片与文件/语音/视频虽然报文形状不同，
    下游只需要一个解析入口。

    非法 hex（长度不对 / 含非 hex 字符）抛 :class:`KeyError_`。
    """
    if not isinstance(aeskey_hex, str):
        raise KeyError_(
            f"image_item.aeskey 必须是字符串，收到 {type(aeskey_hex).__name__}"
        )
    text = aeskey_hex.strip()
    if len(text) != KEY_HEX_CHARS:
        raise KeyError_(
            f"image_item.aeskey 应为 {KEY_HEX_CHARS} 位十六进制，收到 {len(text)} 位"
        )
    try:
        raw = bytes.fromhex(text)
    except ValueError as exc:
        raise KeyError_(
            f"image_item.aeskey 含非十六进制字符: {text!r}"
        ) from exc
    return base64.b64encode(raw).decode("ascii")


__all__ = [
    "BLOCK_SIZE",
    "KEY_BYTES",
    "KEY_HEX_CHARS",
    "KeyError_",
    "MediaCryptoError",
    "PaddingError",
    "aes_ecb_decrypt",
    "aes_ecb_encrypt",
    "decode_media_aes_key",
    "encode_key_for_wire",
    "normalize_image_aeskey",
    "padded_size",
    "pkcs7_pad",
    "pkcs7_unpad",
]
