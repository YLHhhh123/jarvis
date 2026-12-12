"""数据源目录：18 个源的静态声明。

# 原实现怎么做的

`core/sources/source_catalog.py`（709 行 / 31KB）是一个巨大的字典，每个源一个
`SourceEntry` 冻结数据类，字段 40 多个：身份（`source_id`/`source_enum`/
`source_type`/`provider_family`）、配置定位（`config_group`/`config_key`）、
解析分发（`parser_name`/`presentation_type`/`text_presenter_key`）、
规则（`report_policy`/`intensity_mode`/`priority`）、连接（`connection_group`/
`connection_handler`/`connection_url`/`connection_backup_url`）、
路由（`provider_message_types`/`provider_source_names`/`payload_signatures`/
`payload_exclusions`/`payload_predicates`）、融合（`institution_key`/
`fusion_group`/`fusion_role`/`dispatch_family`）。

# 这里怎么处理

字段分两类，**分别处理**：

1. **解析真需要的**（身份、类型、时区、字段名、指纹前缀）→ 保留成
   `SourceEntry` 的字段，逐条从原目录抄；
2. **只服务于 WebSocket 路由的**（`connection_handler`、`payload_signatures`、
   `payload_exclusions`、`payload_predicates`、`provider_message_types`）→
   **不保留**。Jarvis 没有 WS 客户端，那套「按载荷特征在一条多路复用流里判别
   消息类型」的路由逻辑整块失去意义 —— 每个源现在由自己的 HTTP 端点单独取。

`connection_url` 保留但**换了语义**：原值是 WebSocket 地址，这里换成
「该源的 HTTP 轮询地址」（已知的用真实地址，未知的留空并在 `http_backed`
上标 `False`）。

# 18 个源 → 4 个提供方家族

| 家族 | 源 |
| --- | --- |
| `fan_studio`（WS 聚合） | `cea_fanstudio`、`cea_pr_fanstudio`、`cwa_fanstudio`、`cwa_fanstudio_report`、`jma_fanstudio`、`cenc_fanstudio`、`usgs_fanstudio`、`china_tsunami_fanstudio`、`china_weather_fanstudio` |
| `wolfx`（HTTP JSON） | `cea_wolfx`、`cwa_wolfx`、`jma_wolfx`、`cenc_wolfx`、`jma_wolfx_info` |
| `p2p`（HTTP JSON） | `jma_p2p`、`jma_p2p_info`、`jma_tsunami_p2p` |
| `global_quake`（WS protobuf） | `global_quake` |

**「6 个源」在任务描述里指的是 6 个机构**（中国地震台网、气象局、台湾气象署、
日本气象厅、USGS、Global Quake）；这里按原目录保留 **18 条通道**，因为它们
两两之间的报次策略、时区、指纹前缀、强度制式都不同 —— 合并会丢语义。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class SourceType(Enum):
    """领域数据类型。原 `SourceType` 逐字照抄。"""

    EARTHQUAKE_WARNING = "earthquake_warning"
    EARTHQUAKE_INFO = "earthquake_info"
    TSUNAMI = "tsunami"
    WEATHER = "weather"


class ProviderFamily(Enum):
    """协议提供方家族。原 `ProviderFamily` 逐字照抄。"""

    FAN_STUDIO = "fan_studio"
    P2P = "p2p"
    WOLFX = "wolfx"
    GLOBAL_QUAKE = "global_quake"


class FusionRole(Enum):
    """融合主备角色。原 `FusionRole`。"""

    PRIMARY = "primary"
    SECONDARY = "secondary"


@dataclass(frozen=True, slots=True)
class SourceEntry:
    """一个数据源的静态声明。

    只保留**解析真用到**的字段。删掉的字段与理由见模块文档。
    """

    source_id: str
    source_enum: str
    source_type: SourceType
    provider_family: ProviderFamily

    #: 配置里的分组与键（`[config]` 下 `source_<id> = true/false`）
    config_group: str
    config_key: str

    #: 走哪个解析器（`dw_parsers.PARSERS` 的键）
    parser_name: str
    #: 展示分类（`dw_format.PRESENTERS` 的键）
    text_presenter_key: str

    #: 报次策略：``cea_cwa`` / ``jma`` / ``none``
    report_policy: str
    #: 强度制式：``intensity``（中国烈度）/ ``shindo``（日本震度）/ ``magnitude``（只有震级）/ ``none``
    intensity_mode: str
    #: 同类源里的优先级，数值越大越优先
    priority: int
    display_name: str

    description: str = ""
    #: 事件发布源的本地时区名（`zoneinfo` 可用 IANA 名）
    default_timezone: str = "Asia/Shanghai"

    #: 原始载荷里表示「发震时刻」的字段名
    event_time_field: str = "occurred_at"
    #: 表示「发布/更新时刻」的字段名
    publish_time_field: str = ""
    #: 表示报次的字段名
    report_num_field: str = ""
    #: 表示「最终报」的布尔字段名
    final_flag_field: str = "is_final"
    #: 表示「情报类型 / 状态变更」的字段名
    issue_type_field: str = ""
    #: 去重指纹前缀（原 `fingerprint_prefix`）
    fingerprint_prefix: str = ""

    #: **HTTP 轮询地址**（原 `connection_url` 是 WebSocket 地址）。
    #: 空串表示「这个源没有公开的 HTTP 端点」→ `http_backed=False`。
    poll_url: str = ""
    #: 该源能否用 HTTP 轮询取数。False 时 `poll_once` 会如实报缺口。
    http_backed: bool = True

    #: 融合分组（同一地震的多个源用同一个 group）
    fusion_group: str = ""
    fusion_role: FusionRole | None = None
    #: 机构标识与中文名（`formatting` 里显示机构用）
    institution_key: str = ""
    institution_display_name: str = ""
    institution_active_name: str = ""

    @property
    def is_earthquake(self) -> bool:
        return self.source_type in (
            SourceType.EARTHQUAKE_WARNING,
            SourceType.EARTHQUAKE_INFO,
        )

    @property
    def is_warning(self) -> bool:
        """地震**预警**（EEW）还是地震**测定**（报告）。"""
        return self.source_type is SourceType.EARTHQUAKE_WARNING

    @property
    def identity_prefix(self) -> str:
        """指纹前缀。空串时退化到 source_id（原 `identity_fingerprint_prefix`）。"""
        return (self.fingerprint_prefix or self.source_id).strip()


#: 18 个源。顺序与原目录一致（按家族聚集）。
SOURCE_CATALOG: dict[str, SourceEntry] = {
    # ======================= 中国地震预警（EEW）=======================
    "cea_fanstudio": SourceEntry(
        source_id="cea_fanstudio",
        source_enum="fan_studio_cea",
        source_type=SourceType.EARTHQUAKE_WARNING,
        provider_family=ProviderFamily.FAN_STUDIO,
        config_group="fan_studio",
        config_key="china_earthquake_warning",
        parser_name="china_eew_parser",
        text_presenter_key="cea_eew",
        report_policy="cea_cwa",
        intensity_mode="intensity",
        priority=1,
        display_name="中国地震预警网",
        description="中国地震预警网（CEA）- FAN Studio WebSocket 聚合",
        default_timezone="Asia/Shanghai",
        publish_time_field="create_time",
        report_num_field="updates",
        fingerprint_prefix="cea",
        http_backed=False,
        fusion_group="china_eew",
        fusion_role=FusionRole.PRIMARY,
        institution_key="china",
        institution_display_name="中国地震预警网",
        institution_active_name="中国地震预警网",
    ),
    "cea_pr_fanstudio": SourceEntry(
        source_id="cea_pr_fanstudio",
        source_enum="fan_studio_cea_pr",
        source_type=SourceType.EARTHQUAKE_WARNING,
        provider_family=ProviderFamily.FAN_STUDIO,
        config_group="fan_studio",
        config_key="china_earthquake_warning_provincial",
        parser_name="china_eew_parser",
        text_presenter_key="cea_eew",
        report_policy="cea_cwa",
        intensity_mode="intensity",
        priority=0,
        display_name="中国地震预警网(省级)",
        description="中国地震预警网（CEA）省级 - FAN Studio WebSocket 聚合",
        default_timezone="Asia/Shanghai",
        publish_time_field="create_time",
        report_num_field="updates",
        fingerprint_prefix="cea",
        http_backed=False,
        fusion_group="china_eew",
        fusion_role=FusionRole.SECONDARY,
        institution_key="china",
        institution_display_name="中国地震预警网（省级）",
        institution_active_name="中国地震预警网",
    ),
    "cea_wolfx": SourceEntry(
        source_id="cea_wolfx",
        source_enum="wolfx_cenc_eew",
        source_type=SourceType.EARTHQUAKE_WARNING,
        provider_family=ProviderFamily.WOLFX,
        config_group="wolfx",
        config_key="china_earthquake_warning",
        parser_name="china_eew_wolfx_parser",
        text_presenter_key="cea_eew",
        report_policy="cea_cwa",
        intensity_mode="intensity",
        priority=1,
        display_name="中国地震预警网 (Wolfx)",
        description="中国地震预警网（CENC EEW）- Wolfx HTTP",
        default_timezone="Asia/Shanghai",
        report_num_field="updates",
        fingerprint_prefix="cea",
        poll_url="https://ws-api.wolfx.jp/cenc_eew.json",
        fusion_group="china_eew",
        fusion_role=FusionRole.SECONDARY,
        institution_key="china",
        institution_display_name="中国地震预警网（Wolfx）",
        institution_active_name="中国地震预警网",
    ),
    # ======================= 台湾地震预警（EEW）=======================
    "cwa_fanstudio": SourceEntry(
        source_id="cwa_fanstudio",
        source_enum="fan_studio_cwa",
        source_type=SourceType.EARTHQUAKE_WARNING,
        provider_family=ProviderFamily.FAN_STUDIO,
        config_group="fan_studio",
        config_key="taiwan_earthquake_warning",
        parser_name="taiwan_eew_parser",
        text_presenter_key="cwa_eew",
        report_policy="cea_cwa",
        intensity_mode="shindo",
        priority=1,
        display_name="台湾中央气象署",
        description="台湾中央气象署地震预警 - FAN Studio WebSocket 聚合",
        default_timezone="Asia/Taipei",
        publish_time_field="create_time",
        report_num_field="updates",
        fingerprint_prefix="cwa",
        http_backed=False,
        fusion_group="taiwan_eew",
        fusion_role=FusionRole.PRIMARY,
        institution_key="taiwan",
        institution_display_name="台湾中央气象署",
        institution_active_name="台湾气象署",
    ),
    "cwa_fanstudio_report": SourceEntry(
        source_id="cwa_fanstudio_report",
        source_enum="fan_studio_cwa_report",
        source_type=SourceType.EARTHQUAKE_INFO,
        provider_family=ProviderFamily.FAN_STUDIO,
        config_group="fan_studio",
        config_key="taiwan_earthquake_report",
        parser_name="taiwan_report_parser",
        text_presenter_key="cwa_report",
        report_policy="cea_cwa",
        intensity_mode="shindo",
        priority=1,
        display_name="台湾中央气象署(测定)",
        description="台湾中央气象署地震报告 - FAN Studio WebSocket 聚合",
        default_timezone="Asia/Taipei",
        publish_time_field="create_time",
        report_num_field="updates",
        fingerprint_prefix="cwa",
        http_backed=False,
        fusion_group="taiwan_report",
        fusion_role=FusionRole.PRIMARY,
        institution_key="taiwan",
        institution_display_name="台湾中央气象署（测定）",
        institution_active_name="台湾气象署",
    ),
    "cwa_wolfx": SourceEntry(
        source_id="cwa_wolfx",
        source_enum="wolfx_cwa_eew",
        source_type=SourceType.EARTHQUAKE_WARNING,
        provider_family=ProviderFamily.WOLFX,
        config_group="wolfx",
        config_key="taiwan_earthquake_warning",
        parser_name="taiwan_eew_parser",
        text_presenter_key="cwa_eew",
        report_policy="cea_cwa",
        intensity_mode="shindo",
        priority=0,
        display_name="台湾中央气象署 (Wolfx)",
        description="台湾中央气象署地震预警 - Wolfx HTTP",
        default_timezone="Asia/Taipei",
        report_num_field="updates",
        fingerprint_prefix="cwa",
        poll_url="https://ws-api.wolfx.jp/cwa_eew.json",
        fusion_group="taiwan_eew",
        fusion_role=FusionRole.SECONDARY,
        institution_key="taiwan",
        institution_display_name="台湾中央气象署（Wolfx）",
        institution_active_name="台湾气象署",
    ),
    # ======================= 日本地震预警（EEW）=======================
    "jma_fanstudio": SourceEntry(
        source_id="jma_fanstudio",
        source_enum="fan_studio_jma",
        source_type=SourceType.EARTHQUAKE_WARNING,
        provider_family=ProviderFamily.FAN_STUDIO,
        config_group="fan_studio",
        config_key="japan_earthquake_warning",
        parser_name="japan_eew_parser",
        text_presenter_key="jma_eew",
        report_policy="jma",
        intensity_mode="shindo",
        priority=1,
        display_name="日本气象厅",
        description="日本气象厅紧急地震速报 - FAN Studio WebSocket 聚合",
        default_timezone="Asia/Tokyo",
        publish_time_field="create_time",
        report_num_field="updates",
        issue_type_field="infoTypeName",
        fingerprint_prefix="jma",
        http_backed=False,
        fusion_group="japan_eew",
        fusion_role=FusionRole.PRIMARY,
        institution_key="japan",
        institution_display_name="日本气象厅",
        institution_active_name="日本气象厅",
    ),
    "jma_p2p": SourceEntry(
        source_id="jma_p2p",
        source_enum="p2p_eew",
        source_type=SourceType.EARTHQUAKE_WARNING,
        provider_family=ProviderFamily.P2P,
        config_group="p2p_earthquake",
        config_key="japan_earthquake_warning",
        parser_name="japan_eew_p2p_parser",
        text_presenter_key="jma_eew",
        report_policy="jma",
        intensity_mode="shindo",
        priority=1,
        display_name="日本气象厅 (P2P)",
        description="日本气象厅紧急地震速报 - P2P地震情报 HTTP",
        default_timezone="Asia/Tokyo",
        report_num_field="serial",
        issue_type_field="issue_type",
        fingerprint_prefix="jma",
        poll_url="https://api.p2pquake.net/v2/history?codes=556&limit=5",
        fusion_group="japan_eew",
        fusion_role=FusionRole.SECONDARY,
        institution_key="japan",
        institution_display_name="日本气象厅（P2P）",
        institution_active_name="日本气象厅",
    ),
    "jma_wolfx": SourceEntry(
        source_id="jma_wolfx",
        source_enum="wolfx_jma_eew",
        source_type=SourceType.EARTHQUAKE_WARNING,
        provider_family=ProviderFamily.WOLFX,
        config_group="wolfx",
        config_key="japan_earthquake_warning",
        parser_name="japan_eew_parser",
        text_presenter_key="jma_eew",
        report_policy="jma",
        intensity_mode="shindo",
        priority=0,
        display_name="日本气象厅 (Wolfx)",
        description="日本气象厅紧急地震速报 - Wolfx HTTP",
        default_timezone="Asia/Tokyo",
        report_num_field="updates",
        issue_type_field="infoTypeName",
        fingerprint_prefix="jma",
        poll_url="https://ws-api.wolfx.jp/jma_eew.json",
        fusion_group="japan_eew",
        fusion_role=FusionRole.SECONDARY,
        institution_key="japan",
        institution_display_name="日本气象厅（Wolfx）",
        institution_active_name="日本气象厅",
    ),
    # ======================= 全球地震（Global Quake）===================
    "global_quake": SourceEntry(
        source_id="global_quake",
        source_enum="global_quake",
        source_type=SourceType.EARTHQUAKE_INFO,
        provider_family=ProviderFamily.GLOBAL_QUAKE,
        config_group="global_quake",
        config_key="enabled",
        parser_name="global_quake_parser",
        text_presenter_key="global_quake_report",
        report_policy="none",
        intensity_mode="magnitude",
        priority=1,
        display_name="Global Quake",
        description="Global Quake 自建/公共服务（WebSocket protobuf）",
        default_timezone="UTC",
        fingerprint_prefix="gq",
        http_backed=False,
        fusion_group="global_report",
        fusion_role=FusionRole.SECONDARY,
        institution_key="global",
        institution_display_name="Global Quake",
        institution_active_name="Global Quake",
    ),
    # ======================= 中国地震测定 ===========================
    "cenc_fanstudio": SourceEntry(
        source_id="cenc_fanstudio",
        source_enum="fan_studio_cenc",
        source_type=SourceType.EARTHQUAKE_INFO,
        provider_family=ProviderFamily.FAN_STUDIO,
        config_group="fan_studio",
        config_key="china_earthquake_report",
        parser_name="china_report_parser",
        text_presenter_key="cenc_report",
        report_policy="cea_cwa",
        intensity_mode="intensity",
        priority=1,
        display_name="中国地震台网",
        description="中国地震台网（CENC）地震测定 - FAN Studio WebSocket 聚合",
        default_timezone="Asia/Shanghai",
        publish_time_field="create_time",
        report_num_field="updates",
        fingerprint_prefix="cenc",
        http_backed=False,
        fusion_group="china_report",
        fusion_role=FusionRole.PRIMARY,
        institution_key="china",
        institution_display_name="中国地震台网",
        institution_active_name="中国地震台网",
    ),
    "cenc_wolfx": SourceEntry(
        source_id="cenc_wolfx",
        source_enum="wolfx_cenc_eq",
        source_type=SourceType.EARTHQUAKE_INFO,
        provider_family=ProviderFamily.WOLFX,
        config_group="wolfx",
        config_key="china_earthquake_report",
        parser_name="china_report_wolfx_parser",
        text_presenter_key="cenc_report",
        report_policy="cea_cwa",
        intensity_mode="intensity",
        priority=1,
        display_name="中国地震台网 (Wolfx)",
        description="中国地震台网（CENC）地震测定列表 - Wolfx HTTP",
        default_timezone="Asia/Shanghai",
        fingerprint_prefix="cenc",
        poll_url="https://ws-api.wolfx.jp/cenc_eqlist.json",
        fusion_group="china_report",
        fusion_role=FusionRole.SECONDARY,
        institution_key="china",
        institution_display_name="中国地震台网（Wolfx）",
        institution_active_name="中国地震台网",
    ),
    # ======================= 日本地震测定 ===========================
    "jma_p2p_info": SourceEntry(
        source_id="jma_p2p_info",
        source_enum="p2p_earthquake",
        source_type=SourceType.EARTHQUAKE_INFO,
        provider_family=ProviderFamily.P2P,
        config_group="p2p_earthquake",
        config_key="japan_earthquake_report",
        parser_name="japan_report_parser",
        text_presenter_key="jma_report",
        report_policy="none",
        intensity_mode="shindo",
        priority=1,
        display_name="日本气象厅(测定)",
        description="日本气象厅地震情报 - P2P地震情报 HTTP",
        default_timezone="Asia/Tokyo",
        fingerprint_prefix="jma",
        poll_url="https://api.p2pquake.net/v2/history?codes=551&limit=5",
        fusion_group="japan_report",
        fusion_role=FusionRole.PRIMARY,
        institution_key="japan",
        institution_display_name="日本气象厅（测定）",
        institution_active_name="日本气象厅",
    ),
    "jma_wolfx_info": SourceEntry(
        source_id="jma_wolfx_info",
        source_enum="wolfx_jma_eq",
        source_type=SourceType.EARTHQUAKE_INFO,
        provider_family=ProviderFamily.WOLFX,
        config_group="wolfx",
        config_key="japan_earthquake_report",
        parser_name="japan_report_wolfx_parser",
        text_presenter_key="jma_report",
        report_policy="none",
        intensity_mode="shindo",
        priority=0,
        display_name="日本气象厅(测定, Wolfx)",
        description="日本气象厅地震情报列表 - Wolfx HTTP",
        default_timezone="Asia/Tokyo",
        fingerprint_prefix="jma",
        poll_url="https://ws-api.wolfx.jp/jma_eqlist.json",
        fusion_group="japan_report",
        fusion_role=FusionRole.SECONDARY,
        institution_key="japan",
        institution_display_name="日本气象厅（测定, Wolfx）",
        institution_active_name="日本气象厅",
    ),
    # ======================= 美国地质调查局 =========================
    "usgs_fanstudio": SourceEntry(
        source_id="usgs_fanstudio",
        source_enum="fan_studio_usgs",
        source_type=SourceType.EARTHQUAKE_INFO,
        provider_family=ProviderFamily.FAN_STUDIO,
        config_group="fan_studio",
        config_key="usgs_earthquake",
        parser_name="global_report_parser",
        text_presenter_key="usgs_report",
        report_policy="none",
        intensity_mode="magnitude",
        priority=1,
        display_name="美国地质调查局",
        description="USGS 地震测定 - FAN Studio WebSocket 聚合",
        default_timezone="UTC",
        publish_time_field="time",
        issue_type_field="status",
        fingerprint_prefix="usgs",
        http_backed=False,
        fusion_group="global_report",
        fusion_role=FusionRole.PRIMARY,
        institution_key="usgs",
        institution_display_name="美国地质调查局",
        institution_active_name="USGS",
    ),
    # ======================= 海啸 ===================================
    "china_tsunami_fanstudio": SourceEntry(
        source_id="china_tsunami_fanstudio",
        source_enum="fan_studio_tsunami",
        source_type=SourceType.TSUNAMI,
        provider_family=ProviderFamily.FAN_STUDIO,
        config_group="fan_studio",
        config_key="china_tsunami",
        parser_name="china_tsunami_parser",
        text_presenter_key="tsunami_cn",
        report_policy="none",
        intensity_mode="none",
        priority=1,
        display_name="中国海啸预警中心",
        description="自然资源部海啸预警中心 - FAN Studio WebSocket 聚合",
        default_timezone="Asia/Shanghai",
        publish_time_field="time",
        fingerprint_prefix="cn_tsunami",
        http_backed=False,
        fusion_group="tsunami",
        fusion_role=FusionRole.PRIMARY,
        institution_key="china",
        institution_display_name="自然资源部海啸预警中心",
        institution_active_name="海啸预警中心",
    ),
    "jma_tsunami_p2p": SourceEntry(
        source_id="jma_tsunami_p2p",
        source_enum="p2p_tsunami",
        source_type=SourceType.TSUNAMI,
        provider_family=ProviderFamily.P2P,
        config_group="p2p_earthquake",
        config_key="japan_jma_tsunami",
        parser_name="japan_tsunami_parser",
        text_presenter_key="tsunami_jma",
        report_policy="none",
        intensity_mode="none",
        priority=1,
        display_name="日本气象厅(津波)",
        description="日本气象厅津波予報 - P2P地震情报 HTTP",
        default_timezone="Asia/Tokyo",
        fingerprint_prefix="jma_tsunami",
        poll_url="https://api.p2pquake.net/v2/history?codes=552&limit=5",
        fusion_group="tsunami",
        fusion_role=FusionRole.SECONDARY,
        institution_key="japan",
        institution_display_name="日本气象厅（津波）",
        institution_active_name="日本气象厅",
    ),
    # ======================= 气象 ===================================
    "china_weather_fanstudio": SourceEntry(
        source_id="china_weather_fanstudio",
        source_enum="fan_studio_weather",
        source_type=SourceType.WEATHER,
        provider_family=ProviderFamily.FAN_STUDIO,
        config_group="fan_studio",
        config_key="china_weather_alarm",
        parser_name="weather_alarm_parser",
        text_presenter_key="weather_cn",
        report_policy="none",
        intensity_mode="none",
        priority=1,
        display_name="中国气象局",
        description="中国气象局气象预警 - FAN Studio WebSocket 聚合",
        default_timezone="Asia/Shanghai",
        publish_time_field="issue_time",
        fingerprint_prefix="cn_weather",
        http_backed=False,
        fusion_group="weather",
        fusion_role=FusionRole.PRIMARY,
        institution_key="china",
        institution_display_name="中国气象局",
        institution_active_name="气象局",
    ),
}


def get_source_entry(source_id: str) -> SourceEntry | None:
    """按 id 取目录项。原 `get_source_entry` 同语义。"""
    return SOURCE_CATALOG.get((source_id or "").strip())


def sources_of_type(source_type: SourceType) -> list[SourceEntry]:
    return [entry for entry in SOURCE_CATALOG.values() if entry.source_type is source_type]


def http_backed_sources() -> list[SourceEntry]:
    """能用 HTTP 轮询取数的源（`poll_once` 只跑这些）。"""
    return [entry for entry in SOURCE_CATALOG.values() if entry.http_backed and entry.poll_url]


def ws_only_sources() -> list[SourceEntry]:
    """只走 WebSocket 的源。`poll_once` 会为它们报缺口，**不静默跳过**。"""
    return [entry for entry in SOURCE_CATALOG.values() if not entry.http_backed]


def fusion_groups() -> dict[str, list[SourceEntry]]:
    """按 `fusion_group` 分组（同一地震的多源用同一组做融合）。"""
    groups: dict[str, list[SourceEntry]] = {}
    for entry in SOURCE_CATALOG.values():
        if entry.fusion_group:
            groups.setdefault(entry.fusion_group, []).append(entry)
    for members in groups.values():
        members.sort(key=lambda item: (-item.priority, item.source_id))
    return groups


__all__ = [
    "SOURCE_CATALOG",
    "FusionRole",
    "ProviderFamily",
    "SourceEntry",
    "SourceType",
    "fusion_groups",
    "get_source_entry",
    "http_backed_sources",
    "sources_of_type",
    "ws_only_sources",
]
