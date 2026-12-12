"""跨插件平台动作的**一致性锁定测试**。

# 这份测试防的是什么

49 个插件标着 `partial`，但「缺什么」散落在 49 份 README 的自由文本里。
于是同一类缺口会被写成三种说法，而**没人能一眼看出哪些是真缺、哪些只是
「宿主没装配」**。这次审计把这件事变成可执行的断言：

1. **插件声明的动作必须在 CATALOG 里，或明确出现在它自己的 MISSING 列表**。
   否则就是「插件在调一个宿主根本不知道的动作」——运行期只会得到
   `KeyError` 或 `PlatformCapabilityMissing`，而作者以为它能用。
2. **框架层真正能执行的动作只有 `message.send_text` / `session.context`**。
   这条会随适配器实现进度变化，所以断言写成「只允许这两个 + 已知扩展」，
   而不是硬编码数字 —— 补了新动作时这条测试会红，提醒更新状态表。
3. **`docs/PLUGIN-STATUS.md` 的表格行数与插件数一致**，且每个 `partial`
   都在文档里被归入一个缺口组。文档与代码不同步时立刻发现。

刻意放在 `plugins/_platform/`（下划线开头）：宿主 `loader.discover()` 会跳过它，
不会被当成插件加载；`unittest discover` 仍会递归进来。
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent.parent
CORE_DIR = HOST_DIR.parent / "core"
for _p in (str(HOST_DIR), str(HERE), str(CORE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import platform_api  # noqa: E402
import host_api  # noqa: E402

PLUGINS_DIR = HOST_DIR / "plugins"
STATUS_DOC = HOST_DIR.parent.parent / "docs" / "PLUGIN-STATUS.md"

#: 框架层（`jarvis_adapter.actions.PlatformActionHandler`）真正实现的动作。
#: 补了新动作就把名字加进来 —— 这条是**有意**要红的。
FRAMEWORK_ACTIONS = {"message.send_text", "session.context"}

#: `platform_api.CATALOG` 现在**只装平台动作**（要适配器在线才能做）。
#: 宿主能力（`host.*` / `media.download` / `auth.resolve_tier`）搬去了
#: `host_api`，`command.dispatch_in_group` 在 `host_api.UNSUPPORTED` 里
#: 明确标注「Jarvis 没有命令分发器」。
#:
#: 所以「动作归属」的判据变成：**在 platform_api 或 host_api 任一侧有归属**。
#: 两侧都没有 = 插件用了一个没人认领的名字，运行期必炸。
def known_actions() -> set[str]:
    return set(platform_api.CATALOG) | set(host_api.CATALOG) | {
        name for name in getattr(host_api, "UNSUPPORTED", {})
    }

ACTION_RE = re.compile(r'"((?:message|session|host|auth|command|media|qq|telegram|weixin|music|vm|llm)\.[a-z_.]+)"')

#: 真正的调用点：`platform_api.call(...)` 与 `platform_api.supports(...)`。
#: **不能用「文件里出现的所有字符串」** —— 49 个 README 与 docstring 里
#: 大量举了动作名当例子（`vm.adb_tap` 之类），那会把文档当代码抓。
CALL_RE = re.compile(
    r"platform_api\.(?:call|supports|require)\(\s*(?:\n\s*)?"
    r"(?:\"([^\"]+)\"|([A-Z][A-Z0-9_]*))"
)
#: 模块级常量：`NAME: str = "a.b"` 或 `NAME = "a.b"`。
CONST_RE = re.compile(r"^(?:([A-Z][A-Z0-9_]*))\s*(?::\s*str)?\s*=\s*[\"']([a-z]+\.[a-z_.]+)[\"']", re.M)


def plugin_dirs() -> list[Path]:
    """真实插件目录（跳过 `_` 开头的基建目录与误留的 `parser`）。"""
    out = []
    for d in sorted(PLUGINS_DIR.iterdir()):
        if not d.is_dir() or d.name.startswith("_"):
            continue
        if not (d / "main.py").exists():
            continue
        out.append(d)
    return out


def declared(src: str, var: str) -> set[str]:
    """从源码里读一个动作常量。

    支持三种写法（本批次全都在用）：

    * ``NAME: tuple[str, ...] = ("a.b", "c.d")``  —— 最常见；
    * ``NAME: tuple[str, ...] = ()``               —— 显式「一个都不要」；
    * ``NAME: str = "a.b"``                        —— 单动作常量。

    # 两个必须处理的坑（都是实测踩到的）

    1. **多行元组带行内注释**。`emoji-like` 写的是::

           MISSING_ACTIONS = (
               "qq.set_msg_emoji_like",   # OneBot 扩展：给消息贴 QQ 表情
               "llm.generate",            # 插件主动调模型判情绪
           )

       若正则要求「每行只有 字符串+逗号」，带注释的这两行一个都匹配不上，
       于是整个 MISSING 被读成空集，插件被误判成「调了没人认领的动作」。

    2. **`.*?` 会一路吃到文件末尾的下一个 `)`**。第一版就是这么误报了
       316 条。必须锚定「行首的 `)`」。
    """
    # 多行元组：从 `= (` 到行首的 `)`，允许行内 `#` 注释
    m = re.search(
        r"^" + var + r"\s*:[^=\n]*=\s*\(([^)]*?)\n\s*\)",
        src,
        re.M | re.S,
    )
    if m:
        body = re.sub(r"#[^\n]*", "", m.group(1))  # 先剥注释，再取字符串
        found = set(re.findall(r'"([^"]+)"', body))
        if found:
            return found
        # 空元组也是合法声明
        if not m.group(1).strip():
            return set()
    # 单行元组
    m = re.search(r"^" + var + r"\s*:[^=\n]*=\s*\(([^)\n]*)\)", src, re.M)
    if m:
        body = re.sub(r"#[^\n]*", "", m.group(1))
        return set(re.findall(r'"([^"]+)"', body))
    # 单值常量
    m = re.search(r"^" + var + r'\s*(?::\s*str)?\s*=\s*"([^"]+)"', src, re.M)
    if m:
        return {m.group(1)}
    return set()


def called_actions(src: str) -> set[str]:
    """源码里**真的传给 platform_api 的动作名**。

    两级解析：
    1. 直接字面量 —— `platform_api.call("message.send_text", ...)`；
    2. 常量间接 —— `platform_api.call(COMMAND_LIST_ACTION, ...)`，再回头找
       `COMMAND_LIST_ACTION = "host.list_commands"`。

    第 2 条不能省：本批次里一半以上的插件正是用常量写的（为了 README 与
    代码引用同一份声明），漏掉它们会得到「这个插件什么动作都不调」的假结论。
    """
    consts = {name: value for name, value in CONST_RE.findall(src)}
    out: set[str] = set()
    for literal, const_name in CALL_RE.findall(src):
        if literal:
            out.add(literal)
        elif const_name and const_name in consts:
            out.add(consts[const_name])
    return out


class PluginSource:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.name = path.name
        self.src = (path / "main.py").read_bytes().decode("utf-8", "replace")
        self.readme_path = path / "README.md"
        self.readme = (
            self.readme_path.read_bytes().decode("utf-8", "replace")
            if self.readme_path.exists()
            else ""
        )

    @property
    def declared_actions(self) -> set[str]:
        return declared(self.src, "REQUIRED_ACTIONS")

    @property
    def missing_actions(self) -> set[str]:
        return declared(self.src, "MISSING_ACTIONS") or declared(
            self.src, "MISSING_PLATFORM_ACTION"
        )

    @property
    def literal_actions(self) -> set[str]:
        """真的传进 `platform_api` 的动作名（含常量间接）。"""
        return called_actions(self.src)

    @property
    def status(self) -> str:
        for line in self.readme.splitlines()[:60]:
            if "状态" not in line:
                continue
            if "partial" in line:
                return "partial"
            if "complete" in line:
                return "complete"
        return "unknown"


class TestActionCatalogConsistency(unittest.TestCase):
    """插件不能偷偷调「没人认领」的动作 —— 那在运行期只会得到一个看不懂的错。"""

    def test_every_declared_action_has_an_owner(self):
        """每个声明/调用的动作，必须在 `platform_api` 或 `host_api` 有归属。

        # 为什么判据从「在 CATALOG 里」放宽成「在某一侧有归属」

        `CATALOG` 拆分之后只装平台动作。`host.list_commands` 这类宿主能力搬去了
        `host_api`，`command.dispatch_in_group` 进了 `host_api.UNSUPPORTED`。
        仍然要抓的是「**两侧都没有**」——那才是插件用了一个没人实现的名字。
        """
        owned = known_actions()
        problems = []
        for d in plugin_dirs():
            p = PluginSource(d)
            for action in p.declared_actions | p.literal_actions:
                if action in owned:
                    continue
                if action in p.missing_actions:
                    continue
                problems.append(f"{p.name}: 用了 {action!r}，两侧目录都没有，也没有声明缺失")
        self.assertEqual(problems, [], "动作必须可解释：\n" + "\n".join(problems))

    def test_literal_calls_are_explained(self):
        """代码里 `platform_api.call("x.y")` 的落点同样要可解释。"""
        owned = known_actions()
        problems = []
        for d in plugin_dirs():
            p = PluginSource(d)
            for action in p.literal_actions:
                if action in owned or action in p.missing_actions:
                    continue
                problems.append(f"{p.name}: 代码里调了 {action!r}，但两侧目录都没有")
        self.assertEqual(problems, [], "\n".join(problems))

    def test_framework_action_set_is_explicit(self):
        """框架层能执行的动作必须与状态文档的说法一致。

        这条红了通常意味着：适配器补了新动作，该去更新
        `docs/PLUGIN-STATUS.md` 与各插件的状态了。
        """
        from jarvis_adapter.actions import (
            GENERIC_ACTIONS,
            MEDIA_ACTIONS,
            SUPPORTED_FRAMEWORK_ACTIONS,
        )

        self.assertEqual(
            set(GENERIC_ACTIONS),
            FRAMEWORK_ACTIONS,
            "通用动作集变了。请同步 docs/PLUGIN-STATUS.md 的「已通」一栏。",
        )
        # `SUPPORTED_FRAMEWORK_ACTIONS` 是历史名，可能只含通用动作；
        # 真正可执行的是「通用 + 媒体」。
        executable = set(GENERIC_ACTIONS) | set(MEDIA_ACTIONS)
        self.assertTrue(
            executable <= set(SUPPORTED_FRAMEWORK_ACTIONS) | set(MEDIA_ACTIONS),
            "框架可执行动作集与声明不一致",
        )

    def test_host_actions_land_only_where_designed(self):
        """宿主能力在**内核**侧回答；执行部只该落 `media.download`。

        # 这条的前身与它为什么变了

        协议 v4 时代这条断言的是「执行部一个宿主能力都不认」—— 那时缺口
        就是「宿主能力没有落点」。v5 把四个动作接上了，落点是：

        | 动作 | 落点 | 为什么 |
        |---|---|---|
        | `host.list_commands` | 内核（工具注册表） | 适配器不知道内核注册了什么 |
        | `host.list_personas` | 内核（人格库） | 同上 |
        | `auth.resolve_tier` | 内核（配置 / 如实报错） | 同上 |
        | `media.download` | **执行部**（`builtin/media.rs`） | 只有它有网络 + 受约束的文件系统 |

        所以判据收紧成「执行部只认 media.download」，而不是放开成「什么都行」。
        哪天有人在执行部里塞了 `host.list_commands` 的实现，这条会红 ——
        那意味着「谁答宿主能力」变成了两个地方，而它们会漂移。
        """
        exec_src = (HOST_DIR.parent.parent / "crates" / "jarvis-exec" / "src")
        if not exec_src.exists():  # pragma: no cover - 单独分发适配器时
            self.skipTest("没有 jarvis-exec 源码")
        blob = ""
        for f in exec_src.rglob("*.rs"):
            blob += f.read_bytes().decode("utf-8", "replace")
        landed = {a for a in set(host_api.CATALOG) if a in blob}
        self.assertEqual(
            landed,
            {"media.download"},
            f"执行部只该落 media.download，实际落了：{sorted(landed)}",
        )

    def test_kernel_implements_the_other_three(self):
        """其余三个动作必须在**内核**里有实现（否则它们只是「登记过」）。

        # 为什么这条要读源码

        `host_api.CATALOG` 说「有这个动作」不代表有人答它。v4 时代四个动作
        全都只有目录条目、没有实现 —— 而那正是当时 `UnsupportedHostClient`
        必须存在的原因。现在有了实现，这条把「实现了」也钉进契约。
        """
        kernel_src = (
            HOST_DIR.parent.parent / "crates" / "jarvis" / "src" / "host_abilities.rs"
        )
        if not kernel_src.exists():  # pragma: no cover - 单独分发适配器时
            self.skipTest("没有 jarvis 源码")
        blob = kernel_src.read_bytes().decode("utf-8", "replace")
        for action in (
            "host.list_commands",
            "host.list_personas",
            "auth.resolve_tier",
        ):
            self.assertIn(action, blob, f"内核没有实现 {action}")

    def test_host_call_frame_exists_on_both_sides(self):
        """协议 v5 的 `host_call` / `host_result` 必须两侧都有。

        # 为什么这条在**插件契约**里

        两侧只有一边有帧时，症状是「插件调用挂 30 秒」—— 一个看上去
        像网络问题的现象。这条让它在测试阶段就红。
        """
        import frames
        import frames_v5  # noqa: F401  - 副作用即注册

        self.assertIn("host_call", frames.FRAME_TYPES)
        self.assertIn("host_result", frames.FRAME_TYPES)

        proto = HOST_DIR.parent.parent / "crates" / "jarvis-proto" / "src" / "plugin.rs"
        if not proto.exists():  # pragma: no cover
            self.skipTest("没有 jarvis-proto 源码")
        blob = proto.read_bytes().decode("utf-8", "replace")
        self.assertIn("HostCall(HostCallRequest)", blob)
        self.assertIn("HostResult(HostResultFrame)", blob)


class TestStatusDocSync(unittest.TestCase):
    """文档与代码必须同步。不同步时这条会红，而不是靠人眼比对。"""

    def test_status_doc_exists(self):
        self.assertTrue(
            STATUS_DOC.exists(),
            f"缺少状态总表 {STATUS_DOC}（61 个插件的状态必须有一处唯一真源）",
        )

    def test_status_doc_covers_every_plugin(self):
        if not STATUS_DOC.exists():
            self.skipTest("状态文档还没生成")
        blob = STATUS_DOC.read_bytes().decode("utf-8", "replace")
        missing = [d.name for d in plugin_dirs() if f"`{d.name}`" not in blob and d.name not in blob]
        self.assertEqual(missing, [], f"这些插件没有出现在状态总表里：{missing}")

    def test_partial_plugins_are_grouped(self):
        """每个 partial 都要被归进一个缺口组，否则「缺什么」又变成自由文本。"""
        if not STATUS_DOC.exists():
            self.skipTest("状态文档还没生成")
        blob = STATUS_DOC.read_bytes().decode("utf-8", "replace")
        ungrouped = []
        for d in plugin_dirs():
            p = PluginSource(d)
            if p.status != "partial":
                continue
            # 文档里每一行形如 `| `name` | 状态 | 组 | 缺口 |`
            row = re.search(r"\|\s*`?" + re.escape(p.name) + r"`?\s*\|([^\n]*)", blob)
            if row is None:
                ungrouped.append(p.name)
            elif not row.group(1).strip():
                ungrouped.append(p.name)
        self.assertEqual(ungrouped, [], f"这些 partial 没有在状态表里给出缺口组：{ungrouped}")


if __name__ == "__main__":
    unittest.main()
