"""新增 LLM 供应商（由 `astrbot_plugin_add_supplier` v1.0.0 移植）。

# 原插件解决什么问题

一条 `/addprovider <供应商> <API Key> [模型] [BaseURL] [类型]` 指令把新供应商
直接加进 AstrBot 的 provider 列表并**立即生效**：

1. 按名字查内置速查表（17 家），或别名（`ds` → deepseek、`kimi` → moonshot…）；
2. 查不到就用「自定义供应商」：第一次带 BaseURL 时记进 `sp.global_put`，
   以后同名免填地址；
3. 生成唯一 provider id（重名追加 `_2`），调
   `context.provider_manager.create_provider(cfg)` 真的建实例；
4. `inst.test(timeout=25)` 打通就留着，**失败就 `delete_provider` 回滚**；
5. 成功回一段带脱敏 Key 的摘要。

另有 `/getkey <供应商>`：私聊发 Key，预检撤回权限，延迟自动撤回。

# AstrBot 的什么机制迫使它那样实现

1. **AstrBot 的 provider 是活的运行时对象。** `provider_manager` 有
   `create_provider` / `delete_provider` / `inst_map`，配置改动即时生效，
   不需要重启。所以插件能「先建、再测、失败回滚」—— 这个事务性是 AstrBot
   给的，不是插件自己实现的。
2. **配置树是 `context.get_config()["provider"]`，可读写。**
   所以它能读出现有 id 列表来避重名，能写新条目。
3. **权限靠 `builtin_commands_extension.tier_api` 的三级超管。**
   `get_level(event)` 拿到 0–3，`_min_tier()` 决定门槛（默认 3，开
   `allow_mid_admin` 后 2）。没装那个插件时退到 `event.is_admin()`。
4. **`/getkey` 的撤回靠 OneBot `delete_msg`。** 还有一步
   `_precheck_recall()`：先发一条无害消息再立刻撤掉，确认机器人有撤回权限
   ——「没权限就不发 Key，从源头避免泄露」。这套只在 aiocqhttp 上有意义。
5. **`sp` 是 AstrBot 的跨重启键值存储。** 自定义供应商映射存在那里。

# Jarvis 里换成什么

- **「写配置」这一步没了。** Jarvis 的配置是 `jarvis.toml`（一个
  `[llm]` 段，单一 provider），Python 宿主没有配置文件写权限，也没有
  provider_manager 那种运行时注册表。所以本插件**生成一段可直接粘进
  `jarvis.toml` 的配置片段返回给用户**，而不是自己写文件。
  这是移植里唯一「能力形态变了」的地方：从「执行」变成「产出配置」。
- **连通性测试保留，而且是真的。** `urllib.request` 打
  `<base_url>/models`（OpenAI 兼容的标准端点），带
  `Authorization: Bearer <key>`；401/403 说明 Key 不对，404 说明
  BaseURL 不对（有些站点把 `/models` 关了但 `/chat/completions` 可用，
  这种情况单独提示）。这一层不像原实现那样「能测就代表能用」——
  它只验 Key 与地址，**不验模型名与配额**，README 里写明。
- **速查表原样保留**，17 家 + 13 个别名，包括 `base_url` 与默认模型。
  但 `type` 字段（`openai_chat_completion` 之类）是 AstrBot 的适配器名，
  Jarvis 不需要 —— 用 `compatible` 标记它是不是 OpenAI 兼容形状，
  因为那决定了 `/models` 能不能测。
- **`/getkey` 整个不搬。** 它的全部价值在「私聊 + 延时撤回」，
  Jarvis 没有消息撤回接口。`provider_key_mask()` 这个脱敏函数保留
  （前 6 后 4），用在摘要里。
- **`sp` 自定义映射 → 本地 JSON 文件。** 零依赖，`json` 就够。
  路径默认 `<插件目录>/data/custom_providers.json`，尊重 `$JARVIS_DATA_DIR`。

# 状态

complete —— 速查表、别名、自定义供应商记忆、id 去重、Key 脱敏、
`/models` 连通性测试、配置片段生成全部可用。
与原文唯一的功能性差异是「不自己写配置、不自己建 provider 实例」，
原因是 Jarvis 没有那套运行时注册表；`jarvis.toml` 片段能直接落地，
所以不是能力缺失，是形态换了。
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import plugin_api
from plugin_api import plugin, tool

PLUGIN_ID = "add_supplier"
VERSION = "0.1.0"
PLUGIN_DIR = Path(__file__).resolve().parent

#: 单次连通性测试超时（原插件 `inst.test(timeout=25)`）。
DEFAULT_TEST_TIMEOUT = 25
#: `/models` 响应体上限。
MAX_BODY_BYTES = 512 * 1024
USER_AGENT = "jarvis-plugin-add_supplier/0.1.0"

#: 供应商速查表。原插件 17 条，字段含义：
#:   display      展示名
#:   type         AstrBot 的 provider 适配器类型（jarvis 用不上，保留作记录）
#:   base_url     默认 API BaseURL
#:   model        默认模型
#:   compatible   是否 OpenAI 兼容形状 —— 决定 `/models` 探针有没有意义
PRESETS: dict[str, dict[str, Any]] = {
    "openai": {
        "display": "OpenAI",
        "type": "openai_chat_completion",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "compatible": True,
    },
    "anthropic": {
        "display": "Anthropic",
        "type": "anthropic_chat_completion",
        "base_url": "https://api.anthropic.com",
        "model": "claude-sonnet-4-20250514",
        "compatible": False,
    },
    "gemini": {
        "display": "Google Gemini",
        "type": "googlegenai_chat_completion",
        "base_url": "",
        "model": "gemini-2.0-flash",
        "compatible": False,
    },
    "deepseek": {
        "display": "DeepSeek",
        "type": "openai_chat_completion",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "compatible": True,
    },
    "moonshot": {
        "display": "Moonshot Kimi",
        "type": "openai_chat_completion",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
        "compatible": True,
    },
    "zhipu": {
        "display": "智谱 GLM",
        "type": "zhipu_chat_completion",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
        "compatible": True,
    },
    "qwen": {
        "display": "通义千问",
        "type": "openai_chat_completion",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "compatible": True,
    },
    "siliconflow": {
        "display": "硅基流动",
        "type": "openai_chat_completion",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "deepseek-ai/DeepSeek-V3",
        "compatible": True,
    },
    "openrouter": {
        "display": "OpenRouter",
        "type": "openrouter_chat_completion",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "openai/gpt-4o-mini",
        "compatible": True,
    },
    "groq": {
        "display": "Groq",
        "type": "groq_chat_completion",
        "base_url": "https://api.groq.com/openai/v1",
        "model": "llama-3.3-70b-versatile",
        "compatible": True,
    },
    "xai": {
        "display": "xAI Grok",
        "type": "xai_chat_completion",
        "base_url": "https://api.x.ai/v1",
        "model": "grok-2-latest",
        "compatible": True,
    },
    "volcengine": {
        "display": "火山方舟",
        "type": "openai_chat_completion",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-lite-32k",
        "compatible": True,
    },
    "spark": {
        "display": "讯飞星火",
        "type": "openai_chat_completion",
        "base_url": "https://spark-api-open.xf-yun.com/v1",
        "model": "generalv3.5",
        "compatible": True,
    },
    "baidu": {
        "display": "百度千帆",
        "type": "openai_chat_completion",
        "base_url": "https://qianfan.baidubce.com/v2",
        "model": "ernie-4.0-turbo-8k",
        "compatible": True,
    },
    "minimax": {
        "display": "MiniMax",
        "type": "openai_chat_completion",
        "base_url": "https://api.minimaxi.com/v1",
        "model": "MiniMax-Text-01",
        "compatible": True,
    },
    "stepfun": {
        "display": "阶跃星辰 StepFun",
        "type": "openai_chat_completion",
        "base_url": "https://api.stepfun.com/v1",
        "model": "step-2-16k",
        "compatible": True,
    },
    "modelscope": {
        "display": "ModelScope 魔搭",
        "type": "openai_chat_completion",
        "base_url": "https://api-inference.modelscope.cn/v1",
        "model": "Qwen/Qwen2.5-72B-Instruct",
        "compatible": True,
    },
}

#: 速查表别名（原插件的 `PRESET_ALIASES`，逐条保留）。
PRESET_ALIASES: dict[str, str] = {
    "ds": "deepseek",
    "kimi": "moonshot",
    "glm": "zhipu",
    "dashscope": "qwen",
    "tongyi": "qwen",
    "sf": "siliconflow",
    "or": "openrouter",
    "claude": "anthropic",
    "google": "gemini",
    "doubao": "volcengine",
    "xfyun": "spark",
    "qianfan": "baidu",
    "step": "stepfun",
}

#: 自定义供应商映射的落点（原插件用 `sp.global_put`）。
CUSTOM_MAP_NAME = "custom_providers.json"
CUSTOM_FALLBACK_ID = "custom"


def _load_config() -> dict:
    try:
        raw = (PLUGIN_DIR / "plugin.toml").read_bytes()
    except OSError:
        return {}
    try:
        import tomllib

        data = tomllib.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    section = data.get("config")
    if not isinstance(section, dict):
        return {}
    return {k: v for k, v in section.items() if not isinstance(v, dict)}


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def mask_key(api_key: str) -> str:
    """脱敏：长 Key 留前 6 后 4，短 Key 留前 3 后 2（原插件 `_mask_key`）。"""
    if not isinstance(api_key, str) or not api_key:
        return "(未设置)"
    if len(api_key) <= 10:
        return api_key[:3] + "***" + api_key[-2:]
    return api_key[:6] + "****" + api_key[-4:]


def slugify_id(name: str) -> str:
    """供应商名 → provider id。原插件用同一个正则。"""
    return re.sub(r"[^a-z0-9_-]", "-", name.strip().lower()).strip("-") or CUSTOM_FALLBACK_ID


def resolve_preset(key: str, custom_map: dict | None = None) -> tuple[dict | None, bool]:
    """按「速查表 > 别名 > 已保存的自定义映射」解析。

    返回 `(preset, is_custom)`。原插件的 `_resolve_preset`，语义一致。
    """
    lookup = (key or "").strip().lower()
    preset = PRESETS.get(lookup)
    if preset is None and lookup in PRESET_ALIASES:
        preset = PRESETS.get(PRESET_ALIASES[lookup])
    custom = custom_map or {}
    is_custom = preset is None and lookup in custom
    if is_custom:
        preset = custom[lookup]
    return preset, is_custom


def unique_provider_id(base_id: str, existing: list[str]) -> str:
    """重名追加 `_2`、`_3`…（原插件的 while 循环）。"""
    taken = {str(item) for item in existing}
    if base_id not in taken:
        return base_id
    n = 2
    while f"{base_id}_{n}" in taken:
        n += 1
    return f"{base_id}_{n}"


def toml_escape(value: str) -> str:
    """把字符串塞进 TOML 双引号里。反斜杠与引号必须转义。"""
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def render_jarvis_toml(
    *, base_url: str, api_key: str, model: str, timeout: int = 120, max_tokens: int = 4096
) -> str:
    """生成可直接粘进 `jarvis.toml` 的 `[llm]` 段。

    Jarvis 只有一段 `[llm]`（单一主模型），没有 AstrBot 那种 provider 列表，
    所以片段是替换式的而不是追加式的 —— 这一点在注释里写明，
    免得用户以为它会「加一个」。
    """
    lines = [
        "# 由 jarvis 插件 add_supplier 生成。",
        "# Jarvis 只有一段 [llm]：把下面几行替换进 jarvis.toml 的 [llm] 段（不是追加）。",
        "# 凭据更推荐走环境变量 jarvis_LLM_KEY，避免配置文件进版本库。",
        "[llm]",
        f'base_url = "{toml_escape(base_url)}"',
        f'api_key = "{toml_escape(api_key)}"',
        f'model = "{toml_escape(model)}"',
        f"timeout_seconds = {timeout}",
        "max_retries = 2",
        "temperature = 0.7",
        f"max_tokens = {max_tokens}",
    ]
    return "\n".join(lines) + "\n"


def render_env_hint(api_key: str) -> str:
    """等价的环境变量写法（凭据建议只走 env）。"""
    return f"jarvis_LLM_KEY={api_key}"


class SupplierError(RuntimeError):
    """可预期的失败。人话。"""


def probe_models(
    base_url: str, api_key: str, *, timeout: int = DEFAULT_TEST_TIMEOUT, opener=None
) -> dict:
    """打 `<base_url>/models` 验 Key 与地址。零依赖，只 `urllib.request`。

    结论分四类，都返回 dict 而不是抛异常 —— 调用方要能把整段结论给模型：

    - `ok=True`  拿到 2xx 且是 JSON → 顺带给出模型数与前几个名字
    - `reason="auth"`     401/403 → Key 不对
    - `reason="not_found"` 404    → 地址不对，或这个站点没开 /models
    - `reason="network"`  连不上/超时
    - `reason="bad_body"` 2xx 但不是 JSON

    **它只验 Key 与地址。** 模型名是否存在、配额够不够、能不能真的对话，
    都不在这一步的结论里 —— 原插件的 `inst.test()` 也是这个深度。
    """
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return {"ok": False, "reason": "no_base_url", "error": "BaseURL 为空，无法测试"}
    if not api_key or not str(api_key).strip():
        return {"ok": False, "reason": "no_key", "error": "API Key 为空，无法测试"}

    url = f"{base}/models"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {str(api_key).strip()}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    open_func = opener if opener is not None else urllib.request.urlopen
    try:
        with open_func(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            raw = response.read(MAX_BODY_BYTES)
    except urllib.error.HTTPError as exc:
        close = getattr(exc, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # pragma: no cover
                pass
        code = getattr(exc, "code", 0)
        if code in (401, 403):
            return {
                "ok": False,
                "reason": "auth",
                "status": code,
                "error": f"Key 被拒绝（HTTP {code}）：Key 不对或没有该模型的权限",
                "url": url,
            }
        if code == 404:
            return {
                "ok": False,
                "reason": "not_found",
                "status": code,
                "error": (
                    "HTTP 404：BaseURL 不对，或这个站点没开 /models 端点。"
                    "有些站只提供 /chat/completions，这种情况可以跳过测试直接填配置。"
                ),
                "url": url,
            }
        return {
            "ok": False,
            "reason": "http",
            "status": code,
            "error": f"HTTP {code}",
            "url": url,
        }
    except urllib.error.URLError as exc:
        return {
            "ok": False,
            "reason": "network",
            "error": f"连不上 {base}：{getattr(exc, 'reason', exc)}",
            "url": url,
        }
    except TimeoutError:
        return {
            "ok": False,
            "reason": "timeout",
            "error": f"请求超时（{timeout}s）",
            "url": url,
        }

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {
            "ok": False,
            "reason": "bad_body",
            "status": status,
            "error": "2xx 但返回的不是 JSON —— 地址可能指到了一个网页",
            "url": url,
        }

    models: list[str] = []
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    mid = item.get("id") or item.get("name")
                    if isinstance(mid, str) and mid.strip():
                        models.append(mid.strip())

    return {
        "ok": True,
        "reason": "ok",
        "status": status,
        "url": url,
        "model_count": len(models),
        "models_sample": models[:10],
    }


class AddSupplierPlugin:
    """供应商解析 + 连通性测试 + 配置片段生成。"""

    def __init__(self, config: dict | None = None, *, opener=None) -> None:
        merged = _load_config()
        if config:
            merged.update({k: v for k, v in config.items() if not isinstance(v, dict)})
        self.config = merged

        self.test_timeout = _as_int(merged.get("test_timeout"), DEFAULT_TEST_TIMEOUT)
        if self.test_timeout <= 0:
            self.test_timeout = DEFAULT_TEST_TIMEOUT

        map_path = str(merged.get("custom_map_path") or "").strip()
        if map_path:
            self.custom_map_path = (
                Path(map_path) if Path(map_path).is_absolute() else PLUGIN_DIR / map_path
            )
        else:
            data_root = os.environ.get("JARVIS_DATA_DIR")
            self.custom_map_path = (
                Path(data_root) / PLUGIN_ID / CUSTOM_MAP_NAME
                if data_root
                else PLUGIN_DIR / "data" / CUSTOM_MAP_NAME
            )
        #: 测试注入点；生产恒为 None（走 urllib.request.urlopen）。
        self._opener = opener

    # -- 自定义映射 -------------------------------------------------------

    def load_custom_map(self) -> dict:
        """读已保存的自定义供应商。坏文件按空处理，但会留 `.bad` 副本。"""
        path = self.custom_map_path
        if not path.is_file():
            return {}
        try:
            raw = path.read_bytes().decode("utf-8")
        except OSError:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            try:
                path.with_suffix(path.suffix + ".bad").write_bytes(raw.encode("utf-8"))
            except OSError:
                pass
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            str(k).lower(): v
            for k, v in data.items()
            if isinstance(v, dict) and isinstance(v.get("base_url"), str)
        }

    def save_custom_map(self, data: dict) -> bool:
        """原子写。返回是否成功（写不了不算致命，用户仍拿到了配置片段）。"""
        try:
            self.custom_map_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.custom_map_path.with_suffix(self.custom_map_path.suffix + ".tmp")
            tmp.write_bytes(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
            os.replace(tmp, self.custom_map_path)
            return True
        except OSError:
            return False

    # -- 解析 -------------------------------------------------------------

    def resolve(
        self, name: str, *, model: str = "", base_url: str = "", provider_type: str = ""
    ) -> dict:
        """把指令参数解析成最终配置 + 记忆动作。**不写文件、不联网**。

        解析顺序与原插件一致：显式参数 > 预设默认 > 兜底。
        返回值里 `ok=False` 时 `error` 是给用户看的人话。
        """
        key = (name or "").strip().lower()
        if not key:
            return {"ok": False, "error": "供应商名称不能为空"}

        custom_map = self.load_custom_map()
        preset, is_custom = resolve_preset(key, custom_map)
        display = (preset or {}).get("display") or key

        final_base = (base_url or "").strip() or (preset.get("base_url") if preset else "") or ""
        final_model = (model or "").strip() or (preset.get("model") if preset else "") or ""
        final_type = (provider_type or "").strip() or (preset.get("type") if preset else "") or ""

        if not final_base:
            hint = f"可用速查表：{', '.join(sorted(PRESETS))}"
            if custom_map:
                hint += f"；已记住的自定义：{'、'.join(sorted(custom_map))}"
            return {
                "ok": False,
                "error": f"未识别供应商「{name}」，且未提供 BaseURL。{hint}",
            }
        if not final_model:
            return {
                "ok": False,
                "error": (
                    f"供应商「{display}」没有默认模型，请显式给一个 model。"
                    "（Jarvis 的 [llm].model 是必填的，不能留空。）"
                ),
            }

        compatible = bool((preset or {}).get("compatible", True))
        memory_action = "none"
        if is_custom:
            entry = dict(preset)
            changed = False
            for src, dst in (("base_url", base_url), ("model", model), ("type", provider_type)):
                value = (dst or "").strip()
                if value and value != entry.get(src):
                    entry[src] = value
                    changed = True
            if changed:
                custom_map[key] = entry
                memory_action = "update"
        elif preset is None:
            custom_map[key] = {
                "base_url": final_base,
                "model": final_model,
                "type": final_type,
                "compatible": True,
            }
            memory_action = "remember"

        return {
            "ok": True,
            "key": key,
            "display": display,
            "is_custom": is_custom,
            "base_url": final_base,
            "model": final_model,
            "provider_type": final_type,
            "compatible": compatible,
            "memory_action": memory_action,
            "custom_map": custom_map,
        }

    # -- 工具 -------------------------------------------------------------

    @tool(
        "add_supplier",
        "把一个 LLM 供应商整理成可直接粘进 jarvis.toml 的 [llm] 配置片段，并测试 Key 与 "
        "BaseURL 是否可用（打 /models）。供应商名支持速查表与别名（ds/kimi/glm/tongyi/sf…）；"
        "首次用自定义名字时带上 base_url，之后会被记住。"
        "注意：本插件只生成配置片段，不写 jarvis.toml。",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "供应商名或别名"},
                "api_key": {"type": "string", "description": "API Key（只用于测试与片段，不落盘）"},
                "model": {"type": "string", "description": "模型名，可省略（用供应商默认）"},
                "base_url": {"type": "string", "description": "BaseURL，可省略"},
                "provider_type": {"type": "string", "description": "适配器类型，可省略"},
                "test": {
                    "type": "boolean",
                    "description": "是否真的打一次 /models 验连通性（默认 true）",
                },
            },
            "required": ["name", "api_key"],
        },
    )
    async def add_supplier(self, args):
        api_key = str(args.get("api_key") or "").strip()
        if not api_key:
            return {"ok": False, "error": "缺少 API Key"}

        resolved = self.resolve(
            str(args.get("name") or ""),
            model=str(args.get("model") or ""),
            base_url=str(args.get("base_url") or ""),
            provider_type=str(args.get("provider_type") or ""),
        )
        if not resolved["ok"]:
            return resolved

        # 记忆动作只在这一步落盘 —— 上面 `resolve()` 是纯函数（除读文件）。
        memory_saved = False
        if resolved["memory_action"] in ("remember", "update"):
            memory_saved = self.save_custom_map(resolved["custom_map"])

        probe: dict[str, Any] = {"ok": False, "reason": "skipped", "error": "按参数要求跳过测试"}
        if args.get("test", True):
            if resolved["compatible"]:
                probe = probe_models(
                    resolved["base_url"],
                    api_key,
                    timeout=self.test_timeout,
                    opener=self._opener,
                )
            else:
                probe = {
                    "ok": False,
                    "reason": "not_openai_compatible",
                    "error": (
                        f"{resolved['display']} 不是 OpenAI 兼容形状，/models 探针没有意义。"
                        "配置片段仍然可用，但连通性未验证。"
                    ),
                }

        payload = {
            "ok": True,
            "provider": resolved["display"],
            "provider_id": slugify_id(resolved["key"]),
            "base_url": resolved["base_url"],
            "model": resolved["model"],
            "provider_type": resolved["provider_type"],
            "openai_compatible": resolved["compatible"],
            "key_masked": mask_key(api_key),
            "tested": bool(args.get("test", True)),
            "test": probe,
            "jarvis_toml": render_jarvis_toml(
                base_url=resolved["base_url"], api_key=api_key, model=resolved["model"]
            ),
            "env_hint": render_env_hint(api_key),
            "memory_action": resolved["memory_action"],
            "memory_saved": memory_saved,
            "note": (
                "配置片段是**替换** jarvis.toml 的 [llm] 段，不是追加 —— "
                "Jarvis 只有一段 [llm]。本插件不写文件。"
            ),
        }
        if probe.get("ok") is not True and probe.get("reason") not in ("skipped",):
            payload["warning"] = probe.get("error")
        return payload

    @tool(
        "list_suppliers",
        "列出内置速查表里的全部供应商（默认地址与默认模型）以及已记住的自定义供应商。"
        "想知道 add_supplier 的 name 参数能填什么时调用。",
        {"type": "object", "properties": {}, "required": []},
    )
    async def list_suppliers(self, args):
        custom = self.load_custom_map()
        return {
            "ok": True,
            "presets": [
                {
                    "name": key,
                    "display": preset["display"],
                    "base_url": preset["base_url"],
                    "model": preset["model"],
                    "openai_compatible": preset.get("compatible", True),
                }
                for key, preset in sorted(PRESETS.items())
            ],
            "aliases": dict(sorted(PRESET_ALIASES.items())),
            "custom": [
                {"name": key, **{k: v for k, v in entry.items() if k != "display"}}
                for key, entry in sorted(custom.items())
            ],
            "custom_map_path": str(self.custom_map_path),
        }

    @tool(
        "probe_supplier",
        "只测连通性，不改任何配置：给 base_url 与 api_key，打 /models 看 Key 与地址对不对。",
        {
            "type": "object",
            "properties": {
                "base_url": {"type": "string", "description": "API BaseURL"},
                "api_key": {"type": "string", "description": "API Key"},
                "timeout": {"type": "integer", "description": "超时秒数，可省略"},
            },
            "required": ["base_url", "api_key"],
        },
    )
    async def probe_supplier(self, args):
        timeout = _as_int(args.get("timeout"), self.test_timeout)
        if timeout <= 0:
            timeout = self.test_timeout
        result = probe_models(
            str(args.get("base_url") or ""),
            str(args.get("api_key") or ""),
            timeout=timeout,
            opener=self._opener,
        )
        result["key_masked"] = mask_key(str(args.get("api_key") or ""))
        return result


AddSupplierPlugin = plugin(
    id=PLUGIN_ID,
    version=VERSION,
    description="新增 LLM 供应商：速查表解析 + /models 连通性测试 + 生成 jarvis.toml 片段",
    capabilities=[plugin_api.CAP_TOOLS],
)(AddSupplierPlugin)
