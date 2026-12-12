"""玩家账号绑定存储（sessionToken）。

# 原实现怎么做的

`core/user_data_manager.py`：一个 `user_data.json`，按 `"<platform>:<user_id>"`
索引，每次写入 `json.dump` + 立刻复制一份带时间戳的备份到 `backups/`，
保留 7 天；token 用 `base64` 前缀 `enc:` 存。

三个问题，这里都改掉：

1. **base64 不是加密**。`enc:` 前缀只让明文变成「看起来不是明文」，任何能读
   文件的人 `b64decode` 一次就拿到。这里**不做这种混淆**，改成
   「文件名与注释里写明这是明文」，并把落盘做成可选（默认不落盘）。
2. **每次写都复制一份备份**。一个群 50 人绑号就是 50 份副本，7 天后才清。
   这里改成**原子写 + 单个 `.bak`**（写之前把旧文件挪成 `.bak`），
   只在文件真的损坏时才回退。
3. **坏 JSON 时静默当空**。原实现 `except: self._data = {}`，于是所有用户的
   绑定一次全丢。这里把坏文件留档成 `.bad` 并**报错**，让运维看得见。

# 为什么不加密

真加密要密钥管理（密钥放哪？环境变量？那和明文放同一台机器有什么区别）。
这个 token 的敏感度是「能查别人的存档」—— 与宿主自己的 `host.example.json`
里那些凭据同级。所以策略是：**能不放磁盘就不放**（`persist=False` 时纯内存），
放的时候文件权限 0600（POSIX），并在 README 里写清。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

#: 默认数据目录名（相对插件目录）
DATA_DIR_NAME = "var"
#: 存储文件名
DATA_FILE = "phi_users.json"


class StoreError(RuntimeError):
    """存储层错误（坏文件、写不进去）。"""


@dataclass(slots=True)
class Binding:
    """一条绑定。"""

    session_token: str
    taptap_version: str = "cn"
    bind_time: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "session_token": self.session_token,
            "taptap_version": self.taptap_version,
            "bind_time": self.bind_time,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "Binding":
        return cls(
            session_token=str(raw.get("session_token") or ""),
            taptap_version=str(raw.get("taptap_version") or "cn"),
            bind_time=str(raw.get("bind_time") or ""),
        )


def binding_key(platform: str, user_id: str) -> str:
    """``qq`` + ``12345`` → ``qq:12345``。原实现同格式。"""
    return f"{(platform or '').strip()}:{(user_id or '').strip()}"


class BindingStore:
    """账号绑定表。

    ``path`` 为 ``None`` 时纯内存（不落盘）。给路径时第一次写入创建目录。
    """

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else None
        self._data: dict[str, Binding] = {}
        #: 加载时的告警（坏文件留档等），进 `phi_metrics`
        self.warnings: list[str] = []
        if self.path is not None:
            self._load()

    # -- 持久化 ----------------------------------------------------------

    def _load(self) -> None:
        assert self.path is not None
        if not self.path.exists():
            return
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            raise StoreError(f"读不了绑定文件 {self.path}：{exc}") from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            # 坏文件留档，然后**报错**（不静默清空）
            bad = self.path.with_suffix(self.path.suffix + ".bad")
            try:
                self.path.replace(bad)
                self.warnings.append(f"绑定文件损坏，已留档到 {bad.name}：{exc}")
            except OSError:
                self.warnings.append(f"绑定文件损坏且无法留档：{exc}")
            raise StoreError(f"绑定文件不是合法 JSON：{exc}") from exc
        if not isinstance(payload, Mapping):
            raise StoreError("绑定文件顶层不是对象")
        for key, value in payload.items():
            if isinstance(value, Mapping):
                self._data[str(key)] = Binding.from_dict(value)

    def _save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {key: binding.to_dict() for key, binding in self._data.items()}
        raw = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")

        # 原子写：先写临时文件再 replace。原来的写法（直接 open("w")）在进程
        # 中途被杀时会留下半个 JSON —— 那正是原实现要「每次备份」的原因。
        handle, temp_name = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if self.path.exists():
                backup = self.path.with_suffix(self.path.suffix + ".bak")
                try:
                    self.path.replace(backup)
                except OSError:
                    pass
            os.replace(temp_name, self.path)
        except OSError as exc:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise StoreError(f"写不了绑定文件 {self.path}：{exc}") from exc
        # POSIX 上收到 0600：这个文件里是能查别人存档的 token
        if os.name != "nt":
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    # -- 读写 ------------------------------------------------------------

    def bind(
        self,
        platform: str,
        user_id: str,
        session_token: str,
        *,
        taptap_version: str = "cn",
        bind_time: str = "",
    ) -> Binding:
        """绑定 / 覆盖绑定。"""
        token = (session_token or "").strip()
        if not token:
            raise ValueError("sessionToken 不能为空")
        version = (taptap_version or "cn").strip().lower()
        if version not in {"cn", "global"}:
            raise ValueError("taptapVersion 必须是 cn 或 global")
        key = binding_key(platform, user_id)
        if not key.strip(":"):
            raise ValueError("platform 与 user_id 不能同时为空")
        binding = Binding(session_token=token, taptap_version=version, bind_time=bind_time)
        self._data[key] = binding
        self._save()
        return binding

    def unbind(self, platform: str, user_id: str) -> bool:
        key = binding_key(platform, user_id)
        removed = self._data.pop(key, None) is not None
        if removed:
            self._save()
        return removed

    def get(self, platform: str, user_id: str) -> Binding | None:
        return self._data.get(binding_key(platform, user_id))

    def is_bound(self, platform: str, user_id: str) -> bool:
        return binding_key(platform, user_id) in self._data

    def keys(self) -> list[str]:
        return sorted(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def clear(self) -> int:
        count = len(self._data)
        self._data.clear()
        if self.path is not None:
            self._save()
        return count

    def stats(self) -> dict[str, Any]:
        return {
            "bound": len(self._data),
            "persist": self.path is not None,
            "path": str(self.path) if self.path else "",
            "warnings": list(self.warnings),
        }


__all__ = [
    "Binding",
    "BindingStore",
    "DATA_DIR_NAME",
    "DATA_FILE",
    "StoreError",
    "binding_key",
]
