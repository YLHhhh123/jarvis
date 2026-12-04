"""iLink 扫码登录 + 登录产物持久化。

两条登录路径
------------
1. **qrcode**（首次）：取二维码 → 用户用手机微信扫 → 轮询状态 →
   ``confirmed`` 时一次性拿到 ``bot_token`` / ``ilink_bot_id`` /
   ``ilink_user_id`` / **``baseurl``** → 落盘。
2. **token**（已登录过）：配置里直接填 ``bot_token``，跳过扫码。

本模块只做这两件事，不含长轮询收消息（那在 ``adapter.py``）。

状态机（逐条对齐 AstrBot ``_poll_qr_status`` + 官方协议文档）
------------------------------------------------------------
::

    wait                      继续轮询（请求失败/超时也归入这里）
    scaned                    已扫码，继续等 confirmed
    confirmed                 拿凭证 → 保存
    expired                   过期，重取二维码；超过 3 次放弃
    need_verifycode*          手机侧要数字 PIN：本次不带，下一轮带
    verify_code_blocked       PIN 错太多次：重取二维码，计数同 expired
    scaned_but_redirect       轮询换到 https://<redirect_host>
    binded_redirect           这个 Bot 已绑过本客户端，不再签发新凭证

**最关键的一条：``confirmed`` 里的 ``baseurl`` 必须覆盖默认地址。**

漏了的表现是「登录成功、但 getUpdates 一直空返回」——因为账号被调度到了
别的集群，请求打到了不认识的 host 上。AstrBot 在 ``_poll_qr_status`` 里
做的是 ``self.base_url = login_session.base_url.rstrip("/")``，
``_save_account_state`` 再把它写进配置。这里同样把它写进状态文件。

为什么 PIN 走这条轮询、不走实名 CGI
----------------------------------
官方文档：「PIN 只出现在这条轮询上。实名 CGI 不接收 ``verify_code``。」
而且返回 ``need_verifycode`` 的**那一次**请求不能带 PIN（带了也无效），
必须下一次带上——所以代码里 ``pending_pin`` 的赋值与 ``continue`` 是配对的。

为什么不用 ``qrcode`` 库当硬依赖
--------------------------------
框架的依赖集里没有 ``qrcode``（它需要 Pillow 或纯 Python 渲染，属于
「只在扫码这一刻有用」的东西）。所以本模块**可选**使用它：
装了就在终端画 ASCII 二维码，没装就退化成打印可渲染的 URL
（AstrBot 也会额外打印一个 ``api.qrserver.com`` 链接，这是同一个思路）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from .api import (
    DEFAULT_BASE_URL,
    DEFAULT_BOT_TYPE,
    ILinkAPI,
    ILinkAPIError,
    ILinkAuthError,
    ILinkNetworkError,
)

logger = logging.getLogger(__name__)

#: 二维码登录的默认总超时（秒）。官方文档的 480 秒等待上限，AstrBot 同值。
DEFAULT_LOGIN_TIMEOUT_SECONDS = 480.0

#: 二维码过期后的最大重取次数（不含首次）。超过就放弃，等运维介入。
MAX_QR_REFRESH = 3

#: 两次状态轮询之间的间隔（秒）。AstrBot 的 ``qr_poll_interval`` 默认 1。
DEFAULT_QR_POLL_INTERVAL = 1.0

#: 单次状态轮询的等待时长（秒）。官方文档：客户端单次等待 35 秒。
DEFAULT_QR_POLL_TIMEOUT_SECONDS = 35.0

#: 登录状态文件里 ``version`` 字段的当前值。将来结构变了靠它做迁移。
STATE_VERSION = 1

#: 状态文件名。相对路径按插件的 state_dir 解析。
DEFAULT_STATE_FILE = "ilink-state.json"

#: 终端二维码用的渲染服务（与 AstrBot 一致）。仅在本地没有 qrcode 库时使用。
QR_RENDER_SERVICE = "https://api.qrserver.com/v1/create-qr-code/?size=300x300&data="


# --------------------------------------------------------------------------- #
# 登录产物
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class LoginState:
    """登录产物。字段名与报文/配置文件一一对应，不做改名。

    ``base_url`` 是**服务端下发**的那个（不是配置里的默认值）。
    ``bot_id`` 是 ``ilink_bot_id``（bot 自己的 id，进 session 与日志）。
    ``user_id`` 是 ``ilink_user_id``（扫码那个人的 id）。
    """

    token: str = ""
    base_url: str = ""
    bot_id: str = ""
    user_id: str = ""
    saved_at: int = 0

    @property
    def ready(self) -> bool:
        """有没有可用的 token。空 token 等于没登录。"""
        return bool(self.token.strip())

    def effective_base_url(self, fallback: str = DEFAULT_BASE_URL) -> str:
        """登录下发的 base_url 优先，没有才用 fallback（配置/默认）。

        **这个方法是整个登录链路上最容易被绕过的一处**，所以单独成方法：
        任何拼 URL 的地方都必须先过它，避免有人直接读 ``state.base_url``
        拿到空串然后拼出 ``/ilink/bot/getupdates`` 这种相对地址。
        """
        chosen = (self.base_url or "").strip() or fallback
        return chosen.rstrip("/")

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "token": self.token,
            "base_url": self.base_url,
            "bot_id": self.bot_id,
            "user_id": self.user_id,
            "saved_at": self.saved_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LoginState":
        """从 JSON 恢复。**宽进**：缺字段用默认值，坏类型当空串。

        为什么宽进：状态文件是「上次运行的副产品」，磁盘写一半、被手工改错、
        跨版本升级都可能让它残缺。读不动就当作没登录（重新扫码），
        比启动时直接崩要友好得多。
        """

        def _s(key: str) -> str:
            value = data.get(key, "")
            return value.strip() if isinstance(value, str) else ""

        saved_at = data.get("saved_at", 0)
        try:
            saved_at_i = int(saved_at or 0)
        except (TypeError, ValueError):
            saved_at_i = 0

        return cls(
            token=_s("token"),
            base_url=_s("base_url"),
            bot_id=_s("bot_id"),
            user_id=_s("user_id"),
            saved_at=saved_at_i,
        )

    def describe(self) -> str:
        """一行摘要，用于日志。**不含 token**。"""
        if not self.ready:
            return "未登录"
        return (
            f"bot={self.bot_id or '?'} user={self.user_id or '?'} "
            f"base_url={self.base_url or '(默认)'}"
        )


def resolve_state_path(state_dir: Path, state_file: str) -> Path:
    """把 ``state_file`` 解析成绝对路径。

    相对路径按 ``state_dir`` 解析（框架的 ``[core] data_dir`` / CWD）；
    绝对路径原样使用（允许运维把 token 放到别处，比如 tmpfs 或加密卷）。
    """
    p = Path(state_file or DEFAULT_STATE_FILE)
    if p.is_absolute():
        return p
    return Path(state_dir) / p


def load_state(path: Path) -> LoginState:
    """读状态文件。**不存在/坏文件都返回空状态**，绝不抛异常。

    为什么吞掉所有异常：这是 ``start()`` 里最先跑的几步之一。一个被截断的
    JSON 不该让整个适配器起不来——空状态会自然走到「需要扫码」分支，
    用户重新扫一次就恢复了。
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return LoginState()
    except OSError as exc:
        logger.warning("读取 iLink 登录状态失败（当作未登录）: %s: %s", path, exc)
        return LoginState()

    try:
        data = json.loads(raw)
    except ValueError as exc:
        logger.warning("iLink 登录状态不是合法 JSON（当作未登录）: %s: %s", path, exc)
        return LoginState()

    if not isinstance(data, dict):
        logger.warning("iLink 登录状态不是 JSON 对象（当作未登录）: %s", path)
        return LoginState()

    version = data.get("version", 0)
    if version not in (0, STATE_VERSION):
        # 不认识的版本：仍然尝试按当前结构读（字段名兼容），但留一条日志，
        # 免得将来结构真变了却没人知道为什么行为异常。
        logger.info(
            "iLink 登录状态版本 %r 与当前 %r 不一致，按当前结构尽力解析",
            version,
            STATE_VERSION,
        )
    return LoginState.from_dict(data)


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """原子写一个 JSON 文件。**权限收紧到 0600。**

    为什么原子写：token/cursor 写一半断电 → 下次启动读到截断 JSON →
    当作未登录、游标归零。这不是灾难，但会让「明明刚扫过」变成每天都要扫
    一次、并且可能漏消息。``tmp + os.replace`` 在 POSIX 上是原子的
    （NTFS 上 ``os.replace`` 也是 MoveFileEx 的替换语义），坏不着。

    为什么 chmod 600：文件里有 bot token，等于账号的钥匙。默认 644 会被
    同机其他用户读到。Windows 上 ``chmod`` 只影响只读位，``os.chmod``
    不会报错，所以这里不做平台分支。
    """
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:  # pragma: no cover - Windows/受限文件系统
            logger.debug("无法把 %s 权限设为 0600（已忽略）", tmp)
        os.replace(tmp, path)
    except OSError as exc:
        logger.error("写入 iLink 状态文件失败: %s: %s", path, exc)
        # 清理半成品，避免下次误读一个 .tmp
        try:
            tmp.unlink(missing_ok=True)
        except OSError:  # pragma: no cover
            pass
        raise


def save_state(path: Path, state: LoginState) -> None:
    """把登录产物原子写盘。只写凭证字段（游标/context_token 由 adapter 写）。"""
    write_json_atomic(path, state.to_dict())


def read_state_raw(path: Path) -> dict[str, Any]:
    """读状态文件的**原始 dict**（含 adapter 写的游标等字段）。

    不存在 / 坏文件 → 空 dict。理由同 :func:`load_state`。
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        logger.warning("读取 iLink 状态失败（当作空）: %s: %s", path, exc)
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        logger.warning("iLink 状态不是合法 JSON（当作空）: %s: %s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


# --------------------------------------------------------------------------- #
# 二维码
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class QRCodeSession:
    """一次「取二维码 → 轮询」的会话。

    ``qrcode`` 是给轮询用的**值**，``img_content`` 是给用户看的**内容**
    （通常是个 URL）。官方文档特意强调：「后续状态轮询使用 ``qrcode``，
    不使用 ``qrcode_img_content``」——这两个不能混。
    """

    qrcode: str
    img_content: str
    started_at: float = field(default_factory=time.time)
    refresh_count: int = 0
    """已经重取过几次（过期/PIN 锁定）。从 0 开始，> MAX_QR_REFRESH 放弃。"""

    def expired_by_ttl(self, ttl_seconds: float = 300.0) -> bool:
        """二维码是否已经超过 TTL（默认 5 分钟，官方 ``ACTIVE_LOGIN_TTL_MS``）。"""
        return (time.time() - self.started_at) > ttl_seconds


def render_qrcode(content: str, *, output: str = "terminal", target: Path | None = None) -> str:
    """把二维码内容呈现给用户。返回一句「你该怎么做」的提示。

    ``output="terminal"``
        装了 ``qrcode`` 库 → 直接打 ASCII 到日志（手机扫屏幕）。
        没装 → 打印 ``qrcode_img_content`` 与一个渲染链接。**不报错**：
        扫码是人工动作，多一步复制粘贴比启动失败好。

    ``output="file"``
        写一份 ``<target>.json``（含 ``qrcode`` / ``qrcode_img_content`` /
        ``qr_image_url``），给「把二维码转发到手机上看」的场景用。

    返回值只用于日志，不含 token 之类敏感信息。
    """
    qr_image_url = f"{QR_RENDER_SERVICE}{quote(content)}"

    if output == "file":
        path = Path(target) if target is not None else Path("ilink-qrcode.json")
        payload = {
            "qrcode_img_content": content,
            "qr_image_url": qr_image_url,
            "created_at": int(time.time()),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return (
                f"二维码已写入 {path}；用手机微信扫描其中的 qr_image_url 渲染图，"
                f"或直接访问 {qr_image_url}"
            )
        except OSError as exc:
            logger.warning("写入二维码文件失败（退回终端输出）: %s: %s", path, exc)

    # terminal（或 file 写失败时的兜底）
    try:
        import qrcode as qrcode_lib  # 可选依赖，装了才有

        qr = qrcode_lib.QRCode(border=1)
        qr.add_data(content)
        qr.make(fit=True)
        buffer = []
        qr.print_ascii(out=_ListWriter(buffer), tty=False)
        logger.info("iLink 登录二维码：\n%s", "".join(buffer))
        return "请用手机微信扫描上面终端里的二维码（有效期 5 分钟）"
    except ImportError:
        logger.info(
            "iLink 登录二维码内容：%s\n"
            "（未安装 qrcode 库，无法在终端画图；把上面的链接粘到浏览器，"
            "或用手机微信扫 qr_image_url 渲染出的图）\n"
            "qr_image_url=%s",
            content,
            qr_image_url,
        )
        return f"请打开 {qr_image_url} 用手机微信扫码（或安装 qrcode 库在终端直接看图）"
    except Exception:  # noqa: BLE001 - 渲染失败不该阻断登录
        logger.warning("终端二维码渲染失败（已忽略）", exc_info=True)
        logger.info("iLink 登录二维码内容：%s", content)
        return f"请打开 {qr_image_url} 用手机微信扫码"


class _ListWriter:
    """给 ``qrcode.print_ascii`` 用的最小 ``out`` 适配器。

    它只要求 ``write``（内部用 ``print(..., file=out)``），所以不需要真的
    开一个 ``io.StringIO``——用列表还能顺手把内容拿到日志里。
    """

    __slots__ = ("_buf",)

    def __init__(self, buf: list[str]) -> None:
        self._buf = buf

    def write(self, text: str) -> None:
        self._buf.append(text)


# --------------------------------------------------------------------------- #
# 取二维码
# --------------------------------------------------------------------------- #


async def get_qrcode(
    api: ILinkAPI,
    bot_type: str = DEFAULT_BOT_TYPE,
    *,
    local_tokens: list[str] | None = None,
) -> dict[str, Any]:
    """``POST ilink/bot/get_bot_qrcode?bot_type=3``：取绑定二维码。

    返回 ``{"qrcode": ..., "qrcode_img_content": ...}``（原始 dict）。

    ``local_tokens`` 是**防重复绑定**用的：带上本地已有的 token，服务端认出
    「这号已经绑过这个客户端」就回 ``binded_redirect``，不再签发新凭证。
    官方文档：最多 10 个，可以为空数组。这里截到最近 10 个。

    关于 POST 还是 GET
    -----------------
    官方协议文档写的是 ``POST``；AstrBot 实测用的是 ``GET`` 且能跑通。
    两个形状服务端都接受，但**只有 POST 能带 ``local_token_list`` 请求体**
    （GET 带 body 不通用）。所以这里是 POST 优先，遇到 404/405 才回退 GET
    并打一条 WARNING——回退只为兼容「某些集群只认 GET」的历史情况。
    """
    body: dict[str, Any] = {"local_token_list": list(local_tokens or [])[-10:]}
    params = {"bot_type": str(bot_type)}

    try:
        data = await api._request_json(  # noqa: SLF001 - 同包内部协作
            "POST",
            "ilink/bot/get_bot_qrcode",
            params=params,
            payload=body,
            token_required=False,
            timeout_seconds=30.0,
        )
    except ILinkNetworkError:
        raise
    except ILinkAPIError as exc:
        if exc.status not in (404, 405):
            raise
        logger.warning(
            "get_bot_qrcode 用 POST 返回 HTTP %s，回退到 GET（不影响登录）",
            exc.status,
        )
        data = await api._request_json(  # noqa: SLF001
            "GET",
            "ilink/bot/get_bot_qrcode",
            params=params,
            token_required=False,
            timeout_seconds=30.0,
        )

    qrcode = str(data.get("qrcode", "") or "").strip()
    img_content = str(data.get("qrcode_img_content", "") or "").strip()
    if not qrcode or not img_content:
        raise ILinkAPIError(
            f"get_bot_qrcode 响应缺字段（qrcode/qrcode_img_content）: {data}"
        )
    return data


async def poll_qrcode_status(
    api: ILinkAPI,
    qrcode: str,
    *,
    verify_code: str = "",
    base_url: str = "",
    timeout_seconds: float = DEFAULT_QR_POLL_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """``GET ilink/bot/get_qrcode_status?qrcode=...``：长轮询扫码状态。

    返回原始 dict，``status`` 可能是（官方文档的状态表）::

        wait / scaned / confirmed / expired / need_verifycode* /
        verify_code_blocked / scaned_but_redirect / binded_redirect

    **超时与网络错误一律当 ``wait``**（官方文档：「超时、取消或网络错误都
    当成 status 为 wait，然后继续查」）。这是长轮询的标准写法，也是 AstrBot
    ``request_json`` 抛 ``asyncio.TimeoutError`` 后被 ``run()`` 吞掉的那条路径。

    ``base_url`` 非空时用它（``scaned_but_redirect`` 之后要换 host）。
    ``headers`` 里额外带 ``iLink-App-ClientVersion: 1``——AstrBot 的
    ``_poll_qr_status`` 就是这么做的，实测有效。
    """
    if not qrcode:
        raise ValueError("poll_qrcode_status 需要 qrcode")

    # 这个接口用的是「当前登录会话的 base_url」，还没登录时就是默认地址。
    # 临时改 api.base_url 再改回来是危险的（并发时会串），所以直接构造 URL
    # 走同一套 _request_json —— 它内部会拼 api.base_url。这里用「换 api 的
    # base_url」以外的办法：把相对 endpoint 换成绝对 URL 不行（_url 会再拼），
    # 所以用临时属性 + try/finally，并在调用点保证串行（登录期只有一个协程）。
    original = api.base_url
    if base_url:
        api.base_url = base_url.rstrip("/")
    try:
        params: dict[str, Any] = {"qrcode": qrcode}
        if verify_code:
            params["verify_code"] = verify_code
        try:
            return await api._request_json(  # noqa: SLF001
                "GET",
                "ilink/bot/get_qrcode_status",
                params=params,
                token_required=False,
                timeout_seconds=timeout_seconds,
                extra_headers={"iLink-App-ClientVersion": "1"},
            )
        except ILinkAuthError:
            # 这个接口本来不需要 token；被 401 说明是网关/代理在拦，
            # 不是「状态查询失败」，不该被吞成 wait。
            raise
        except (ILinkNetworkError, ILinkAPIError) as exc:
            logger.debug("二维码状态轮询失败（当作 wait）: %s", exc)
            return {"status": "wait"}
    finally:
        api.base_url = original


# --------------------------------------------------------------------------- #
# 完整登录流程
# --------------------------------------------------------------------------- #

#: 询问用户 PIN 的回调。返回用户输入的数字，空串表示放弃。
AskPinFn = Callable[[bool], str]
#: 展示二维码的回调，参数是 ``qrcode_img_content``，返回提示语。
ShowQRFn = Callable[[str], str]


async def login_flow(
    api: ILinkAPI,
    *,
    bot_type: str = DEFAULT_BOT_TYPE,
    local_tokens: list[str] | None = None,
    show_qr: ShowQRFn | None = None,
    ask_pin: AskPinFn | None = None,
    timeout_seconds: float = DEFAULT_LOGIN_TIMEOUT_SECONDS,
    poll_interval: float = DEFAULT_QR_POLL_INTERVAL,
    poll_timeout_seconds: float = DEFAULT_QR_POLL_TIMEOUT_SECONDS,
    state_path: Path | None = None,
) -> LoginState:
    """跑完整扫码流程，成功时**落盘**并返回 :class:`LoginState`。

    参数
    ----
    api:
        客户端。成功后会就地更新它的 ``token`` 与 ``base_url``。
    show_qr:
        展示二维码的回调（默认写日志）。返回提示语，只用于日志。
    ask_pin:
        需要 PIN 时的询问回调。默认实现读 ``input()``——在无 TTY 的
        服务里会拿到 ``EOFError``，此时按「放弃」处理（抛 ``ILinkAuthError``）。
    state_path:
        非空时把登录产物写到这里（原子写 + 0600）。

    失败语义
    --------
    - 二维码过期且超过重取上限 → :class:`ILinkAuthError`
    - 总超时 → :class:`ILinkAuthError`
    - ``binded_redirect`` → :class:`ILinkAuthError`（已绑定，不再签发）
    - 用户放弃 PIN → :class:`ILinkAuthError`

    **不吞异常**：调用方（``adapter.start``）需要明确知道「没登上」，
    才能决定是重试、告警，还是带着空 token 空转。
    """
    deadline = time.monotonic() + max(1.0, timeout_seconds)
    qr = await _new_qr(api, bot_type=bot_type, local_tokens=local_tokens,
                       show_qr=show_qr, refresh_count=0)

    pending_pin = ""
    while time.monotonic() < deadline:
        # 二维码本身有 TTL（5 分钟）：到点了即使服务端还没说 expired，
        # 也应该重取——否则会一直轮询一个已经没人能扫的码。
        if qr.expired_by_ttl():
            qr = await _refresh_or_fail(
                api, qr, bot_type=bot_type, local_tokens=local_tokens, show_qr=show_qr
            )
            pending_pin = ""
            continue

        raw = await poll_qrcode_status(
            api,
            qr.qrcode,
            verify_code=pending_pin,
            base_url=api.base_url,
            timeout_seconds=poll_timeout_seconds,
        )
        status = str(raw.get("status", "") or "wait").strip() or "wait"

        if "need_verifycode" in status:
            # 官方文档：返回这个状态的**那一次**请求本身不带 verify_code，
            # 下一次才带。所以这里只赋值 + continue，不立刻重发。
            pending_pin = _ask_pin_or_fail(ask_pin, retry=bool(pending_pin))
            await asyncio.sleep(0.5)
            continue

        if status == "scaned":
            # PIN 已被接受（如果带过）。之后不再带。
            pending_pin = ""
            await asyncio.sleep(poll_interval)
            continue

        if status in ("expired", "verify_code_blocked"):
            logger.warning(
                "iLink 二维码%s（第 %d 次），重取中",
                "过期" if status == "expired" else "因 PIN 错误被锁定",
                qr.refresh_count + 1,
            )
            qr = await _refresh_or_fail(
                api, qr, bot_type=bot_type, local_tokens=local_tokens, show_qr=show_qr
            )
            pending_pin = ""
            continue

        if status == "scaned_but_redirect":
            host = str(raw.get("redirect_host", "") or "").strip()
            if host:
                new_base = f"https://{host}" if not host.startswith("http") else host
                logger.info("iLink 扫码后服务端要求换 host：%s", new_base)
                api.base_url = new_base.rstrip("/")
            await asyncio.sleep(poll_interval)
            continue

        if status == "binded_redirect":
            raise ILinkAuthError(
                "这个微信 Bot 已经绑定到本客户端（binded_redirect），"
                "服务端不再签发新凭证。请用状态文件里已有的 token 启动，"
                "或先在小程序侧解绑"
            )

        if status == "confirmed":
            state = _state_from_confirmed(raw, default_base_url=api.base_url)
            # ★ base_url 覆盖：服务端下发的优先，这是「收不到消息」的头号原因。
            api.base_url = state.effective_base_url(api.base_url)
            api.token = state.token
            if state_path is not None:
                state.saved_at = int(time.time())
                save_state(state_path, state)
            logger.info("iLink 登录成功：%s", state.describe())
            return state

        # wait / 其它未知状态：官方文档说「请求失败也按 wait 继续轮询」，
        # 未知状态同样不该让登录直接失败（服务端将来加状态时，重试比崩好）。
        await asyncio.sleep(poll_interval)

    raise ILinkAuthError(
        f"iLink 扫码登录超时（{timeout_seconds:.0f}s）。二维码可能一直没人扫，"
        f"或网络到 ilinkai.weixin.qq.com 不通"
    )


async def _new_qr(
    api: ILinkAPI,
    *,
    bot_type: str,
    local_tokens: list[str] | None,
    show_qr: ShowQRFn | None,
    refresh_count: int,
) -> QRCodeSession:
    """取一张新二维码并展示给用户。"""
    data = await get_qrcode(api, bot_type=bot_type, local_tokens=local_tokens)
    session = QRCodeSession(
        qrcode=str(data["qrcode"]),
        img_content=str(data["qrcode_img_content"]),
        refresh_count=refresh_count,
    )
    hint = show_qr(session.img_content) if show_qr is not None else ""
    logger.info(
        "iLink 二维码已就绪（第 %d 张）：%s", refresh_count + 1, hint or "请扫码"
    )
    return session


async def _refresh_or_fail(
    api: ILinkAPI,
    qr: QRCodeSession,
    *,
    bot_type: str,
    local_tokens: list[str] | None,
    show_qr: ShowQRFn | None,
) -> QRCodeSession:
    """重取二维码；超过 ``MAX_QR_REFRESH`` 抛出 :class:`ILinkAuthError`。

    计数语义与官方文档一致：「刷新计数从 1 开始，每次过期或锁定加 1，
    计数大于 3 时停止」。这里 ``refresh_count`` 存的是「已经重取过几次」，
    所以判断条件是 ``>= MAX_QR_REFRESH``。
    """
    if qr.refresh_count >= MAX_QR_REFRESH:
        raise ILinkAuthError(
            f"二维码已过期/被锁定 {qr.refresh_count} 次（上限 {MAX_QR_REFRESH}），"
            f"停止登录。请稍后重试，或检查是不是有人反复扫错 PIN"
        )
    return await _new_qr(
        api,
        bot_type=bot_type,
        local_tokens=local_tokens,
        show_qr=show_qr,
        refresh_count=qr.refresh_count + 1,
    )


def _ask_pin_or_fail(ask_pin: AskPinFn | None, *, retry: bool) -> str:
    """问用户 PIN。没有回调/读不到输入就放弃（抛 ILinkAuthError）。"""
    if ask_pin is not None:
        value = (ask_pin(retry) or "").strip()
        if value:
            return value
        raise ILinkAuthError("用户未提供 PIN，登录中止")

    try:
        value = input(
            "手机微信要求输入数字验证码，请输入"
            + ("（上次不对，请重试）" if retry else "")
            + "："
        ).strip()
    except (EOFError, OSError):
        raise ILinkAuthError(
            "服务端要求 PIN 验证码，但当前进程没有可交互终端。"
            "请在有终端的环境完成首次登录，或直接配置 bot_token"
        ) from None

    if not value:
        raise ILinkAuthError("未输入 PIN，登录中止")
    return value


def _state_from_confirmed(raw: dict[str, Any], *, default_base_url: str) -> LoginState:
    """把 ``confirmed`` 响应翻译成 :class:`LoginState`。

    字段名严格照官方文档：``bot_token`` / ``ilink_bot_id`` /
    ``baseurl`` / ``ilink_user_id``。注意 ``baseurl`` 是**小写 url**，
    写成 ``base_url`` 会永远拿不到值——这种拼写错误在 JSON 里静默失败。
    """
    token = str(raw.get("bot_token", "") or "").strip()
    if not token:
        raise ILinkAuthError(
            f"登录返回 confirmed 但没有 bot_token（响应字段: {sorted(raw)}）"
        )
    base_url = str(raw.get("baseurl", "") or "").strip() or default_base_url
    return LoginState(
        token=token,
        base_url=base_url.rstrip("/"),
        bot_id=str(raw.get("ilink_bot_id", "") or "").strip(),
        user_id=str(raw.get("ilink_user_id", "") or "").strip(),
    )


__all__ = [
    "AskPinFn",
    "DEFAULT_LOGIN_TIMEOUT_SECONDS",
    "DEFAULT_QR_POLL_INTERVAL",
    "DEFAULT_QR_POLL_TIMEOUT_SECONDS",
    "DEFAULT_STATE_FILE",
    "LoginState",
    "MAX_QR_REFRESH",
    "QRCodeSession",
    "QR_RENDER_SERVICE",
    "ShowQRFn",
    "STATE_VERSION",
    "get_qrcode",
    "load_state",
    "login_flow",
    "poll_qrcode_status",
    "render_qrcode",
    "resolve_state_path",
    "save_state",
]
