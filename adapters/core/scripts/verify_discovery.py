"""三种插件发现方式的实测脚本（不进 pytest，人工跑一遍贴日志）。

用法::

    .venv/bin/python scripts/verify_discovery.py

它会：
1. 在临时目录造一个**目录插件**
2. 在临时目录造一个**内置插件**（模拟 builtin/ 布局）
3. 用 pip 装一个真带 ``Jarvis.adapters`` entry_point 的一次性包
4. 分别验证三种来源，并验证优先级与去重
5. 跑一遍 ``--list-plugins`` / ``--check-config``
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jarvis_adapter.config import load_config  # noqa: E402
from jarvis_adapter.manager import PluginManager  # noqa: E402


PLUGIN_SRC = """\
from jarvis_adapter import AdapterPlugin, OutgoingMessage

class {cls}(AdapterPlugin):
    name = "{name}"
    version = "{version}"
    description = "{desc}"

    async def start(self) -> None:
        self.ctx.logger.info("started (config=%s)", self.ctx.config)

    async def stop(self) -> None:
        self.ctx.logger.info("stopped")

    async def send(self, msg: OutgoingMessage) -> None:
        self.ctx.logger.info("send -> %s: %s", msg.channel_id, msg.text)
"""


def make_plugin(
    base: Path,
    dir_name: str,
    *,
    name: str,
    cls: str = "DemoAdapter",
    version: str = "1.0.0",
    desc: str = "",
    schema: str = "",
) -> Path:
    d = base / dir_name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.toml").write_text(
        textwrap.dedent(
            f"""\
            name = "{name}"
            version = "{version}"
            description = "{desc}"
            entry = "adapter:{cls}"
            """
        )
        + (f"\n[config_schema]\n{schema}\n" if schema else ""),
        encoding="utf-8",
    )
    (d / "adapter.py").write_text(
        PLUGIN_SRC.format(cls=cls, name=name, version=version, desc=desc),
        encoding="utf-8",
    )
    return d


def rule(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


def main() -> int:
    logging.basicConfig(
        level="DEBUG",
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )

    work = Path(tempfile.mkdtemp(prefix="Jarvis-discovery-"))
    try:
        # ---- 1. 目录插件 ----
        rule("① 目录插件（plugin_dirs 扫描）")
        plugin_dirs = work / "plugins"
        make_plugin(
            plugin_dirs,
            "telegram",
            name="telegram",
            desc="Telegram Bot API 适配器",
            schema='bot_token = { type = "string", required = true, secret = true }\n'
            'proxy = { type = "string", default = "" }',
        )
        make_plugin(
            plugin_dirs,
            "webhook",
            name="webhook",
            desc="通用 HTTP Webhook",
            schema='port = { type = "integer", required = true }\n'
            'bind = { type = "string", default = "0.0.0.0" }',
        )
        mgr = PluginManager(plugin_dirs=[plugin_dirs], include_entry_points=False)
        for info in mgr.discover():
            print(f"  {info.describe()}  origin={Path(info.origin).name}")
        print(f"  -> 发现 {len(mgr.discovered)} 个")

        # ---- 2. 内置插件 ----
        rule("② 内置插件（jarvis_adapter/builtin/*/plugin.toml 布局）")
        builtin = work / "builtin"
        make_plugin(builtin, "qq", name="qq", desc="OneBot v11 适配器（内置）")
        mgr2 = PluginManager(builtin_dir=builtin, include_entry_points=False)
        for info in mgr2.discover():
            print(f"  {info.describe()}  source={info.source}")

        # ---- 3. entry_point 插件（真 pip 安装）----
        rule("③ entry_point 插件（真装一个带 Jarvis.adapters 的包到独立目录）")
        ep_site = work / "epsite"
        pkg_src = ep_site / "jarvis_adapter_demo"
        pkg_src.mkdir(parents=True)
        (pkg_src / "__init__.py").write_text(
            textwrap.dedent(
                """\
                from jarvis_adapter import AdapterPlugin, OutgoingMessage

                class EntryPointAdapter(AdapterPlugin):
                    name = "entrypoint_demo"
                    version = "3.2.1"
                    description = "从 entry_point 加载的演示插件"

                    async def start(self) -> None:
                        self.ctx.logger.info("entry_point 插件已启动")

                    async def stop(self) -> None:
                        self.ctx.logger.info("entry_point 插件已停止")

                    async def send(self, msg: OutgoingMessage) -> None:
                        pass
                """
            ),
            encoding="utf-8",
        )
        # 直接铺一个 dist-info：这就是 pip 装完之后 site-packages 里的真实形状。
        # 不用 ``pip install`` 是因为它需要 setuptools 在场（干净 venv 里不一定有），
        # 而 importlib.metadata 只读 dist-info + entry_points.txt，与 pip 无关。
        dist_info = ep_site / "jarvis_adapter_demo-3.2.1.dist-info"
        dist_info.mkdir()
        (dist_info / "METADATA").write_text(
            textwrap.dedent(
                """\
                Metadata-Version: 2.1
                Name: jarvis-adapter-demo
                Version: 3.2.1
                Summary: 演示用 entry_point 插件包
                Requires-Python: >=3.11
                """
            ),
            encoding="utf-8",
        )
        (dist_info / "INSTALLER").write_text("manual\n", encoding="utf-8")
        (dist_info / "entry_points.txt").write_text(
            textwrap.dedent(
                """\
                [Jarvis.adapters]
                entrypoint_demo = jarvis_adapter_demo:EntryPointAdapter
                """
            ),
            encoding="utf-8",
        )
        print(f"  已铺 dist-info: {dist_info.name}/entry_points.txt")

        sys.path.insert(0, str(ep_site))
        import importlib
        import importlib.metadata as ilmd

        importlib.invalidate_caches()
        ilmd.MetadataPathFinder.invalidate_caches()
        found_eps = [
            (ep.name, ep.value) for ep in ilmd.entry_points(group="Jarvis.adapters")
        ]
        print(f"  importlib.metadata 看到: {found_eps}")

        mgr3 = PluginManager(
            plugin_dirs=[plugin_dirs],
            builtin_dir=builtin,
            include_entry_points=True,
        )
        infos3 = mgr3.discover()
        for info in infos3:
            print(f"  {info.describe()}  origin={info.origin}")

        sources = {i.name: i.source for i in infos3}
        print(f"  -> 来源分布: {sources}")

        # ---- 4. 优先级 / 去重 ----
        rule("④ 优先级去重（内置 > entry_point > 目录，同名只留第一个）")
        collide = work / "collide"
        make_plugin(collide, "qq", name="qq", desc="目录里的山寨 qq")
        make_plugin(collide, "telegram", name="telegram", desc="目录里的 telegram")
        mgr4 = PluginManager(
            plugin_dirs=[collide], builtin_dir=builtin, include_entry_points=False
        )
        for info in mgr4.discover():
            print(f"  {info.name:16} source={info.source:12} desc={info.description}")

        # ---- 5. 配置校验 ----
        rule("⑤ 配置校验（缺必填 / 默认值 / secret 打码）")
        cfg = load_config(None, env={})
        print(f"  默认配置: {cfg.describe()}")
        plugin = mgr.load("webhook", {"port": "9100"})
        print(f"  webhook 生效配置: {plugin.ctx.config}")
        plugin = mgr.load("telegram", {"bot_token": "123:ABC"})
        print(f"  telegram 生效配置: {plugin.ctx.config}")
        try:
            mgr.load("telegram", {})
        except Exception as exc:
            print(f"  缺必填 -> {type(exc).__name__}: {exc}")

        # ---- 6. CLI ----
        rule("⑥ CLI：--list-plugins / --check-config")
        conf = work / "config.toml"
        conf.write_text(
            textwrap.dedent(
                f"""\
                [core]
                plugin_dirs = ["{plugin_dirs}"]

                [core.behavior]
                max_reply_chars = 800

                [adapters.telegram]
                enabled = true
                bot_token = "123:ABC"

                [adapters.webhook]
                enabled = true
                port = 9100

                [adapters.telegrm]
                enabled = true
                """
            ),
            encoding="utf-8",
        )
        for args in (["--list-plugins"], ["--check-config"]):
            print()
            print(f"$ python -m jarvis_adapter.main --config config.toml {' '.join(args)}")
            proc = subprocess.run(
                [sys.executable, "-m", "jarvis_adapter.main", "--config", str(conf), *args],
                capture_output=True,
                text=True,
                cwd=str(Path(__file__).resolve().parent.parent),
                env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
            )
            print(proc.stdout.rstrip())
            if proc.stderr.strip():
                print("STDERR:", proc.stderr.rstrip()[-1500:])
            print(f"  rc={proc.returncode}")

        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
