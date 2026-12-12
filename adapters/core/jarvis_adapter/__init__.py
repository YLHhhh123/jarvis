"""Jarvis 适配器框架 —— 公开 API。

写一个插件只需要::

    from jarvis_adapter import AdapterPlugin, IncomingMessage, OutgoingMessage

    class MyAdapter(AdapterPlugin):
        name = "myproto"

        async def start(self) -> None: ...
        async def stop(self) -> None: ...
        async def send(self, msg: OutgoingMessage) -> None: ...

其余（路由、会话、分段、重试、生命周期）都是框架的事。

导出原则
--------
只导出「插件作者需要」和「框架使用者需要」的东西。内部工具
（``_pack`` / ``_split_keep`` 之类）不导出，这样将来重写分段算法
不算破坏兼容。

``__version__`` 独立维护，与插件各自的 ``version`` 无关。
"""

from __future__ import annotations

from .actions import (
    SUPPORTED_FRAMEWORK_ACTIONS,
    PlatformActionError,
    PlatformActionHandler,
    PlatformCapabilityMissing,
    describe_supported_actions,
)
from .action_server import ACTION_PATH, ActionServer
from .brain import BrainClient, ChatResult, HealthResult, client_from_connection
from .config import (
    AppConfig,
    AudioConfig,
    BrainConnection,
    CoreConfig,
    LoggingConfig,
    JarvisConfig,
    load_config,
    resolve_plugin_dirs,
)
from .context import PluginContext, make_plugin_logger
from .errors import (
    AdapterError,
    BrainBadRequest,
    BrainError,
    BrainProtocolError,
    BrainServerError,
    BrainUnavailable,
    ConfigError,
    InvalidMessageError,
    PluginLoadError,
    PluginNameError,
    PluginNotFoundError,
)
from .identity import Member, MemberDirectory
from .manager import PluginInfo, PluginManager, mask_secrets, validate_config
from .media import MediaProcessor, MediaStats
from .message import MEDIA_KINDS, IncomingMessage, MediaAttachment, MemberRole, OutgoingMessage
from .loop_guard import LoopGuard
from .pipeline import Pipeline, PipelineBinder, PipelineStats
from .plugin import AdapterPlugin
from .policies import (
    BUILTIN_POLICIES,
    DEFAULT_POLICY_CHAIN,
    KNOWN_POLICY_NAMES,
    AllowListPolicy,
    BotSelfPolicy,
    ChainPolicy,
    CommandPolicy,
    DecisionContext,
    EmptyPolicy,
    GroupFallbackPolicy,
    GroupGuardPolicy,
    LlmPolicy,
    LoopGuardPolicy,
    MentionPolicy,
    ReplyPolicy,
    build_chain,
    build_policy,
    chain_needs_recent,
    normalize_policy_names,
)
from .router import (
    DEFAULT_VOICE_REPLY,
    VOICE_REPLY_MODES,
    BehaviorConfig,
    Decision,
    GroupRule,
    SkipReason,
    decide,
    split_text,
)
from .session import format_context, format_for_brain, make_session_id
from .transport import (
    BrainTransport,
    HttpTransport,
    StdioTransport,
    TransportRegistry,
    build_transport,
)

__version__ = "0.1.0"

__all__ = [
    # -- 插件契约（写插件只需这些） --
    "AdapterPlugin",
    "IncomingMessage",
    "MediaAttachment",
    "Member",
    "MemberDirectory",
    "MemberRole",
    "OutgoingMessage",
    "PluginContext",
    # -- 语音 / 媒体 --
    "DEFAULT_VOICE_REPLY",
    "MEDIA_KINDS",
    "VOICE_REPLY_MODES",
    "MediaProcessor",
    "MediaStats",
    # -- 判定策略（要不要回这条消息）--
    "BUILTIN_POLICIES",
    "DEFAULT_POLICY_CHAIN",
    "KNOWN_POLICY_NAMES",
    "AllowListPolicy",
    "BotSelfPolicy",
    "ChainPolicy",
    "CommandPolicy",
    "DecisionContext",
    "EmptyPolicy",
    "GroupFallbackPolicy",
    "GroupGuardPolicy",
    "LlmPolicy",
    "LoopGuardPolicy",
    "MentionPolicy",
    "ReplyPolicy",
    "build_chain",
    "build_policy",
    "chain_needs_recent",
    "normalize_policy_names",
    # -- 框架内部但测试/工具需要 --
    "AppConfig",
    "AudioConfig",
    "BehaviorConfig",
    "BrainClient",
    "BrainConnection",
    "BrainTransport",
    "ChatResult",
    "CoreConfig",
    "Decision",
    "GroupRule",
    "HealthResult",
    "HttpTransport",
    "LoggingConfig",
    "LoopGuard",
    "JarvisConfig",
    "StdioTransport",
    "TransportRegistry",
    "build_transport",
    "client_from_connection",
    "Pipeline",
    "PipelineBinder",
    "PipelineStats",
    "PluginInfo",
    "PluginManager",
    "SkipReason",
    "decide",
    "format_context",
    "format_for_brain",
    "load_config",
    "make_plugin_logger",
    "make_session_id",
    "mask_secrets",
    "resolve_plugin_dirs",
    "split_text",
    "validate_config",
    # -- 平台动作（执行部 → 适配器） --
    "ACTION_PATH",
    "SUPPORTED_FRAMEWORK_ACTIONS",
    "ActionServer",
    "PlatformActionError",
    "PlatformActionHandler",
    "PlatformCapabilityMissing",
    "describe_supported_actions",
    # -- 异常 --
    "AdapterError",
    "BrainBadRequest",
    "BrainError",
    "BrainProtocolError",
    "BrainServerError",
    "BrainUnavailable",
    "ConfigError",
    "InvalidMessageError",
    "PluginLoadError",
    "PluginNameError",
    "PluginNotFoundError",
    # -- 版本 --
    "__version__",
]
