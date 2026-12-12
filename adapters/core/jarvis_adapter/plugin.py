"""``AdapterPlugin``：写一个平台适配器只需要继承它。

契约只有四个方法（``start`` / ``stop`` / ``send`` + 继承来的 ``emit``），
其余全是框架的事：路由、会话、分段、重试。

设计取舍
--------
**1. 为什么在 ``__init_subclass__`` 里校验 ``name``，而不是等 ``register``**

插件名会进 session_id（``telegram:group:xxx``）、进日志前缀、进配置键
（``[adapters.telegram]``）。它一旦不合法，报错点会离真正的原因很远——
比如名字写成 ``"Telegram"``，配置里写 ``[adapters.telegram]`` 就永远对不上，
表现出来的现象是「插件装好了但配置没生效」，排查要花半小时。

``__init_subclass__`` 在**类定义的那一刻**就执行，等于把错误提前到 import 期：
插件作者第一次跑 ``python -c "import my_plugin"`` 就能看到
``PluginNameError: 插件名 ... 不合法``，而不是部署到服务器后才发现。

**2. 为什么 ``name`` 空也要报错**

忘了填 ``name`` 是个极常见的复制粘贴事故。如果不报错，插件会以 ``""`` 注册，
日志前缀变成 ``[]``、session_id 变成 ``:group:123``（Jarvis 侧解析出平台为空），
现象是「消息进来了但记忆全串在一起」。这种 bug 比启动失败难查一百倍。
**宁可启动就炸。**

**3. 为什么 ``ctx`` 未 attach 时抛 ``RuntimeError`` 而不是返回 ``None``**

插件在 ``start()`` 之前访问 ``ctx`` 一定是写错了（比如在 ``__init__`` 里就
读配置）。返回 ``None`` 会让错误延后到 ``None.logger.info(...)`` 那一行，
堆栈里全是框架内部帧。直接抛，堆栈的第一帧就是插件的错。

**4. 为什么 ``start`` 不带 ``ctx`` 参数**

设计文档 3.1 的示例里有一处不一致（``start(self, ctx)`` 与「attach(ctx)」并存）。
这里定成 **``attach()`` 先给上下文，``start()`` 无参**，理由：

- 上下文是「插件整个生命周期都要用的东西」，不是一次性的启动参数；
- 启动失败后框架要重试 / 记日志，此时仍然需要 ``ctx.logger``；
- 单一入口，插件里不会出现「``self.ctx`` 和参数 ``ctx`` 哪个才是真的」的疑问。

**5. 为什么提供 ``config_schema`` 类属性**

``plugin.toml`` 是目录插件和内置插件声明配置的主要方式。但 entry_point 插件
（``pip install`` 进来的）理论上可以不带 toml —— 那时 schema 从哪来？
答案是这个类属性。它也是「配置校验」的兜底来源，优先级：插件包里的
``plugin.toml`` > 类属性。

**6. 为什么语音是「可选能力」而不是扩展抽象方法**

语音在平台之间极不均衡：QQ 有 `record` 段、Telegram 有 ``sendVoice``、
Discord 只有附件、企业微信干脆没有。如果把它做成 ``@abstractmethod``，
所有插件（包括三个永远发不了语音的）都得写一个空实现——那只是把「不支持」
伪装成「已实现」，让框架没法据此降级。

所以定成：

- ``supports_voice`` 是**属性**，默认 ``False``；
- ``send_voice`` 有**默认实现**，行为是「降级成文字」。

这样「不支持」是一个可查询的事实，框架能在发送前就知道要不要合成音频
（省掉一次注定失败的 TTS 调用），而不是先合成再发现发不出去。
"""

from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from typing import Any, ClassVar

from .context import PluginContext
from .errors import PluginNameError
from .message import IncomingMessage, OutgoingMessage

#: 合法的插件名：小写字母开头，只含小写字母/数字/下划线。
#:
#: 这个约束不是为了好看：插件名会原样成为 session_id 的一段
#: （``{platform}:{scope}:{id}``），而 Jarvis 侧把它拼进 URL
#: （``DELETE /v1/session/{session_id}``）。带空格、斜杠、大写字母的名字
#: 会在那一层被转义或 404，排查起来离现场很远。
PLUGIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def abstract_method_names(cls: type) -> set[str]:
    """扫描 ``cls`` 及其 MRO，返回**仍然未实现**的抽象方法名集合。

    为什么不用 ``cls.__abstractmethods__``：``ABCMeta.__new__`` 先调
    ``type.__new__``（内部触发 ``__init_subclass__``），**之后**才计算并写入
    ``__abstractmethods__``。所以在 ``__init_subclass__`` 里读它拿到的是
    父类的旧值——中间基类会被误判成「没实现任何方法」。

    这里的规则与 ``ABCMeta`` 一致：
    - 沿 MRO 从底到顶收集所有带 ``__isabstractmethod__`` 的成员；
    - 子类里出现同名成员（不论是否为抽象）就算「已覆盖」。
    """
    pending: set[str] = set()
    for klass in reversed(cls.__mro__):
        for name, value in vars(klass).items():
            if getattr(value, "__isabstractmethod__", False):
                pending.add(name)
            else:
                pending.discard(name)
    return pending


class AdapterPlugin(ABC):
    """所有平台适配器的基类。

    最小实现只需要声明 ``name`` 并实现三个 async 方法::

        class MyAdapter(AdapterPlugin):
            name = "myproto"
            version = "1.0.0"

            async def start(self) -> None:
                ...   # 起连接

            async def stop(self) -> None:
                ...   # 收尾，必须幂等

            async def send(self, msg: OutgoingMessage) -> None:
                ...   # 把回复发出去
    """

    #: 插件唯一标识。**必须**由子类覆盖，且匹配 ``^[a-z][a-z0-9_]*$``。
    name: ClassVar[str] = ""

    #: 语义化版本，仅用于日志与 ``--list-plugins``。
    version: ClassVar[str] = "0.0.0"

    #: 一句话说明，``--list-plugins`` 会打印。
    description: ClassVar[str] = ""

    #: 配置 schema。目录/内置插件的 ``plugin.toml`` 里写的优先级更高；
    #: 这里只是让 entry_point 插件也有地方声明。
    #:
    #: 形状与 ``plugin.toml`` 的 ``[config_schema]`` 一致::
    #:
    #:     config_schema = {
    #:         "bot_token": {"type": "secret", "required": True},
    #:     }
    config_schema: ClassVar[dict[str, Any]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # ``abstractmethod`` 中间层（比如别人写的一层公共基类）也走这里，
        # 所以只要还有未实现的抽象方法就不强制名字——否则框架就没法提供
        # ``BaseOneBotAdapter`` 这类半成品。
        #
        # 注意不能用 ``cls.__abstractmethods__``：``ABCMeta.__new__`` 是在
        # ``type.__new__``（内部会调 ``__init_subclass__``）**之后**才算并写入
        # 这个属性的。此时读到的还是父类的旧值（甚至是 ``AttributeError``），
        # 于是所有中间基类都会被误判成「忘了填 name」。这里自己扫一遍，
        # 时机上才可靠。
        if abstract_method_names(cls):
            return
        cls._validate_name(cls.__dict__.get("name", None), cls)

    @classmethod
    def _validate_name(cls, declared: str | None, where: type) -> None:
        """校验插件名。``declared`` 是 ``cls.__dict__`` 里的原始值。

        为什么读 ``cls.__dict__`` 而不是 ``cls.name``：后者会沿 MRO 找到父类
        的 ``""``，于是「忘了填 name」会被误判成「继承了一个空名字」。
        这里要区分「没填」和「填错了」，两种都要报，但报错信息不同。
        """
        owner = f"{where.__module__}.{where.__qualname__}"
        if declared is None:
            raise PluginNameError(
                f"{owner} 没有声明 name。插件类必须写 name = \"<小写标识符>\"，"
                f"它会成为 session_id 的一段和配置节名。"
            )
        if not isinstance(declared, str):
            raise PluginNameError(
                f"{owner}.name 必须是字符串，收到 {type(declared).__name__}"
            )
        if not declared:
            raise PluginNameError(
                f"{owner}.name 是空字符串。插件名不能为空——"
                f"空名字会让所有插件的 session 混在一起。"
            )
        if not PLUGIN_NAME_RE.match(declared):
            raise PluginNameError(
                f"{owner}.name = {declared!r} 不合法："
                f"必须匹配 {PLUGIN_NAME_RE.pattern}（小写字母开头，"
                f"只含小写字母/数字/下划线）。"
            )

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None

    # -- 框架用的接口 ------------------------------------------------------ #

    @property
    def ctx(self) -> PluginContext:
        """本插件的上下文。未 ``attach`` 时抛 ``RuntimeError``。

        注意：不要在 ``__init__`` 里访问它——那时框架还没把上下文递过来。
        """
        if self._ctx is None:
            raise RuntimeError(
                f"插件 {self.name!r} 还没启动：ctx 尚未注入。"
                f"请在 start() 之后访问 self.ctx，不要在 __init__ 里访问。"
            )
        return self._ctx

    @property
    def is_attached(self) -> bool:
        """上下文是否已注入（框架用它做幂等检查）。"""
        return self._ctx is not None

    def attach(self, ctx: PluginContext) -> None:
        """框架调，插件不要自己调。

        允许重复 attach：重启一个插件时复用同一实例是合法的（框架目前不复用，
        但把「能不能重复 attach」留给未来的重载逻辑，比事后改契约便宜）。
        """
        self._ctx = ctx

    def detach(self) -> None:
        """框架在 ``stop()`` 之后调，把上下文摘掉。

        为什么要有：``stop()`` 里往往要 log 最后一句话，所以不能先摘；
        停完之后留着 ``ctx`` 会让「已停止的插件还能 emit」变成可能——
        那会把消息塞进一个已经关掉的连接。
        """
        self._ctx = None

    async def emit(self, msg: IncomingMessage) -> None:
        """插件收到消息时调这个，把消息交给框架。

        这是插件 → 框架的**唯一**通道。不要在插件里直接调 BrainClient：
        那会绕过 Router（自问自答死循环）和 Session（记忆串台）。
        """
        await self.ctx.emit(msg)

    def __repr__(self) -> str:
        return f"<{type(self).__name__} name={self.name!r} v{self.version}>"

    # -- 子类实现 ---------------------------------------------------------- #

    @abstractmethod
    async def start(self) -> None:
        """起连接。**不允许阻塞**——框架 ``await`` 它，卡住就卡住整个启动。

        需要长时间跑的东西（读 WS 帧、轮询）请自己 ``asyncio.create_task``，
        并把 task 存到实例上，``stop()`` 里取消。

        失败请直接抛异常：框架会记 ERROR 并跳过这个插件，其他插件照常启动。
        """

    @abstractmethod
    async def stop(self) -> None:
        """收尾。**必须幂等**——框架可能因为超时/异常再调一次。

        框架给 5 秒预算，超时就记 WARNING 强制继续。所以这里不要做
        「等所有待发消息发完」这种没上界的事。
        """

    @abstractmethod
    async def send(self, msg: OutgoingMessage) -> None:
        """把一段回复发出去。

        失败请抛异常：框架会记日志并重试一次。重试仍失败则放弃这条分段
        （继续发下一段没有意义，用户会看到残缺的回答）。

        ``OutgoingMessage.as_voice=True`` 的消息**不该**走到这里——框架会
        优先调 :meth:`send_voice`。实现 ``send`` 时可以忽略那个字段。
        """

    # -- 可选能力：语音 ---------------------------------------------------- #

    @property
    def supports_voice(self) -> bool:
        """这个平台能不能发语音。默认 ``False``。

        返回 ``True`` 必须同时覆盖 :meth:`send_voice`，否则框架会在发送时
        得到一个 ``NotImplementedError``（那就比降级成文字糟得多）。

        框架用它在**合成之前**做决定：不支持就不调 TTS，直接发文字。
        省一次上游调用，也省掉「合成好了才发现发不出去」这种最浪费的路径。
        """
        return False

    async def send_voice(self, msg: OutgoingMessage, audio: bytes) -> None:
        """发一条语音。默认实现：**降级成文字**。

        为什么默认是降级而不是抛 ``NotImplementedError``：一条回复已经走完了
        路由、问了大脑、拿到内容，最后因为「这个平台不支持语音」把整条丢掉，
        用户看到的是「bot 不理我」——这是最糟的失败模式。

        降级发的是 ``msg.text``，也就是模型本来要说的原话。用户收到文字而不是
        语音，体验有损但信息不丢。

        支持语音的插件覆盖这个方法，并把 :attr:`supports_voice` 改成 ``True``。

        参数
        ----
        msg:
            出站消息。``msg.text`` 是这段语音对应的文字内容，可用作
            「语音不可播放时的兜底」或日志。
        audio:
            音频字节（WAV / MP3 / OGG…，格式由 Jarvis 的 TTS 决定）。
            插件负责上传。**空字节不该走到这里**——框架在合成失败时已经
            降级成 :meth:`send` 了。
        """
        logger = self.ctx.logger if self.is_attached else _module_logger
        logger.warning(
            "插件 %s 不支持语音，降级成文字发送 channel=%s audio=%dB",
            self.name,
            msg.channel_id,
            len(audio),
        )
        await self.send(
            OutgoingMessage(
                channel_id=msg.channel_id,
                text=msg.text,
                is_group=msg.is_group,
                reply_to_id=msg.reply_to_id,
            )
        )

    # -- 可选能力：出站媒体（图 / 文件） ---------------------------------- #

    @property
    def supports_media(self) -> bool:
        """这个平台能不能发出站媒体（图片 / 文件）。默认 ``False``。

        # 为什么它是「显式声明」而不是从 ``send`` 推断

        ``send`` 在所有平台里都只发**文本**。如果框架假设「能发消息就能发图」，
        那么不支持图的地方会安静地发出一条没有图的空消息，插件拿到
        ``sent: True`` —— 那是最糟的失败模式（看起来成功、实际丢了内容）。

        所以默认值必须是 False：**没说支持，就是没实现**。框架据此在调用时
        给出明确错误，让插件走降级路径（把链接当文本发）。

        返回 ``True`` 必须同时覆盖 :meth:`send_media`。
        """
        return False

    async def send_media(self, msg: OutgoingMessage) -> None:
        """发一条带媒体的消息。默认实现：**明确报错**。

        # 为什么不降级成文字

        语音那条路径可以降级（``send_voice`` 默认发文字，因为文字里就有信息）；
        媒体不一样：``msg.text`` 往往是空的（纯图片），降级发出去等于什么都没发。
        所以这里抛错，由插件/框架决定要不要改发链接。

        # 为什么异常是 ``PlatformCapabilityMissing``

        这是「本平台没实现这个能力」，不是「这次发送失败了」。两者对调用方的
        含义完全不同：前者不该重试，后者可以。
        """
        from .actions import PlatformCapabilityMissing

        raise PlatformCapabilityMissing(
            "message.send_image" if msg.media and msg.media[0].kind == "image" else "message.send_file",
            platform=self.name,
            missing=f"插件 {self.name!r} 没有实现 send_media（supports_media=False）",
            hint="降级成 message.send_text：把媒体地址当文本发出去。",
        )

    # -- 可选能力：平台原生 action ---------------------------------------- #

    async def call_action(self, name: str, params: Any) -> Any:
        """发一个**平台原生**的具名请求（OneBot ``call_action`` / Bot API method）。

        # 为什么是一个通用方法而不是「每个动作一个方法」

        框架层已经把 ``platform_api.CATALOG`` 里的动作翻译成「原生方法名 +
        参数对象」（见 ``actions.QQ_ACTIONS`` / ``TELEGRAM_ACTIONS``）。
        平台侧要做的只是「把这个具名请求发出去」，而那在 OneBot 里是
        ``call_action``、在 Telegram 里是 ``POST /bot<token>/<method>`` ——
        **形状完全一样**。

        如果改成「每个动作一个方法」，9 个平台各要实现十几个方法（其中大半
        平台永远用不到），而框架的映射表就失去意义了。

        默认实现抛 ``PlatformCapabilityMissing``：本平台没有这条传输。
        """
        from .actions import PlatformCapabilityMissing

        raise PlatformCapabilityMissing(
            str(name),
            platform=self.name,
            missing=f"插件 {self.name!r} 没有实现 call_action 传输",
            hint="该平台的原生动作不可用；用 message.send_text 发等价内容作为降级。",
        )


#: 插件未 attach 时的日志出口。只在 ``send_voice`` 的降级分支里用到。
_module_logger = logging.getLogger(__name__)


__all__ = ["PLUGIN_NAME_RE", "AdapterPlugin"]
