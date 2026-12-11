"""测试支撑：临时插件目录 + 子进程宿主交互。

# 为什么测试要起真进程

只测函数的测试会把"host 把日志写进了 stdout"这类 bug 全放过 ——
而那恰好是这套协议最容易踩的坑。所以核心用例走真管道：
写 stdin、读 stdout、断帧序列。

# 为什么插件目录现写不预置

预置 fixture 目录会被 ``discover`` 当插件加载，改一个用例就影响别的。
每个用例在 tmp 里造自己的目录，互不干扰。
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

HOST_DIR = Path(__file__).resolve().parent.parent
HOST_PY = HOST_DIR / "host.py"
if str(HOST_DIR) not in sys.path:
    sys.path.insert(0, str(HOST_DIR))

import frames as frames_mod  # noqa: E402


# ---------------------------------------------------------------------------
# 造插件
# ---------------------------------------------------------------------------

GOOD_PLUGIN_MAIN = '''
from plugin_api import ChatReply, chat_provider, plugin

@plugin(id="{plugin_id}", version="{version}")
class {cls}:
    @chat_provider
    async def complete(self, request):
        messages = request.get("messages") or []
        text = messages[-1]["content"] if messages else ""
        return ChatReply(content="{prefix}" + text, model="{model}")
'''

BROKEN_PLUGIN_MAIN = '''
raise RuntimeError("这个插件故意在导入期炸掉")
'''

NO_DECLARATION_MAIN = '''
VALUE = 1
'''


def write_plugin(
    root: Path,
    directory: str,
    *,
    plugin_id: str,
    main_source: str,
    manifest: str | None = None,
    manifest_name: str = "plugin.toml",
    version: str = "0.1.0",
    extra: Mapping[str, Any] | None = None,
) -> Path:
    """造一个插件目录，返回它的路径。``manifest=None`` 时自动生成。"""
    plugin_dir = root / directory
    plugin_dir.mkdir(parents=True, exist_ok=True)
    if manifest_name == "plugin.json":
        data = {"id": plugin_id, "version": version, "main": "main.py"}
        if extra:
            data.update(extra)
        (plugin_dir / "plugin.json").write_bytes(
            json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        )
    else:
        if manifest is None:
            manifest = (
                f'id = "{plugin_id}"\n'
                f'version = "{version}"\n'
                f'main = "main.py"\n'
                f'description = "测试插件 {plugin_id}"\n'
            )
            if extra:
                for key, value in extra.items():
                    manifest += f"{key} = {json.dumps(value, ensure_ascii=False)}\n"
        (plugin_dir / manifest_name).write_bytes(manifest.encode("utf-8"))
    (plugin_dir / "main.py").write_bytes(main_source.encode("utf-8"))
    return plugin_dir


def make_good_plugin(root: Path, directory: str = "good", *, plugin_id: str = "good", prefix: str = "[good] ") -> Path:
    cls = "Plugin" + "".join(part.capitalize() for part in plugin_id.replace("-", "_").split("_"))
    return write_plugin(
        root,
        directory,
        plugin_id=plugin_id,
        main_source=GOOD_PLUGIN_MAIN.format(
            plugin_id=plugin_id, version="0.1.0", cls=cls, prefix=prefix, model=f"{plugin_id}-model"
        ),
    )


# ---------------------------------------------------------------------------
# 跑宿主
# ---------------------------------------------------------------------------


@dataclass
class HostRun:
    """一次子进程运行的结果。"""

    returncode: int
    stdout: bytes
    stderr: bytes
    argv: list[str]

    @property
    def out_text(self) -> str:
        return self.stdout.decode("utf-8", errors="replace")

    @property
    def err_text(self) -> str:
        return self.stderr.decode("utf-8", errors="replace")

    def frames(self) -> list[dict[str, Any]]:
        """把 stdout 解析成帧 dict 列表。任何非 JSON 行都是硬失败。

        stdout 里出现非 JSON 行 = 日志混进了协议流，这一条必须炸，
        否则"宿主能不能用"永远是个玄学问题。
        """
        result: list[dict[str, Any]] = []
        for index, line in enumerate(self.out_text.splitlines()):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise AssertionError(
                    f"stdout 第 {index + 1} 行不是合法 JSON（日志漏进协议流？）: {line!r} ({exc})"
                ) from exc
            if not isinstance(payload, dict):
                raise AssertionError(f"stdout 第 {index + 1} 行不是 JSON 对象: {line!r}")
            result.append(payload)
        return result

    def types(self) -> list[str]:
        return [frame.get("type", "<no-type>") for frame in self.frames()]

    def first(self, frame_type: str) -> dict[str, Any]:
        for frame in self.frames():
            if frame.get("type") == frame_type:
                return frame
        raise AssertionError(f"没有 {frame_type!r} 帧，实际顺序: {self.types()}")

    def of_type(self, frame_type: str) -> list[dict[str, Any]]:
        return [frame for frame in self.frames() if frame.get("type") == frame_type]


def lines_of(*payloads: Mapping[str, Any] | str) -> bytes:
    """把帧 dict（或原始字符串行）拼成 stdin 的字节。"""
    out: list[str] = []
    for payload in payloads:
        out.append(payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False))
    return ("\n".join(out) + "\n").encode("utf-8")


def run_host(
    stdin: bytes,
    *,
    plugins_dir: Path | str | None = None,
    args: Sequence[str] = (),
    timeout: float = 30.0,
    env: Mapping[str, str] | None = None,
) -> HostRun:
    argv = [sys.executable, str(HOST_PY)]
    if plugins_dir is not None:
        argv += ["--plugins-dir", str(plugins_dir)]
    argv += list(args)
    proc = subprocess.run(
        argv,
        input=stdin,
        capture_output=True,
        timeout=timeout,
        cwd=str(HOST_DIR),
        env=dict(env) if env is not None else None,
    )
    return HostRun(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr, argv=argv)


class HostSession:
    """交互式宿主会话：写一帧、读一帧。

    用途：证明帧是**流式刷出**的，不是攒到 EOF 才吐。
    """

    def __init__(self, *, plugins_dir: Path | str | None = None, timeout: float = 20.0) -> None:
        argv = [sys.executable, str(HOST_PY)]
        if plugins_dir is not None:
            argv += ["--plugins-dir", str(plugins_dir)]
        self._proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(HOST_DIR),
        )
        self.timeout = timeout

    def send(self, payload: Mapping[str, Any] | str) -> None:
        assert self._proc.stdin is not None
        line = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        self._proc.stdin.write((line + "\n").encode("utf-8"))
        self._proc.stdin.flush()

    def read_frame(self, timeout: float | None = None) -> dict[str, Any]:
        assert self._proc.stdout is not None
        box: dict[str, bytes] = {}

        def _read() -> None:
            box["line"] = self._proc.stdout.readline()

        thread = threading.Thread(target=_read, daemon=True)
        thread.start()
        thread.join(timeout if timeout is not None else self.timeout)
        if thread.is_alive():
            raise TimeoutError("等 stdout 超时：宿主可能没 flush，或者把日志写进了 stdout")
        line = box.get("line", b"")
        if not line:
            raise EOFError("stdout 已关闭")
        return json.loads(line.decode("utf-8"))

    def close(self, timeout: float = 20.0) -> tuple[int, str]:
        """关 stdin、等退出，返回 ``(returncode, stderr)``。"""
        assert self._proc.stdin is not None
        try:
            self._proc.stdin.close()
        except OSError:
            pass
        try:
            _out, err = self._proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            _out, err = self._proc.communicate()
            raise
        return self._proc.returncode, err.decode("utf-8", errors="replace")

    def __enter__(self) -> "HostSession":
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._proc.poll() is None:
            try:
                self.close(timeout=5.0)
            except Exception:
                self._proc.kill()


HELLO_V2: dict[str, Any] = {"type": "hello", "protocol_version": 2, "wants": ["chat"]}


def chat_frame(request_id: str = "r-1", content: str = "你好", *, stream: bool = False) -> dict[str, Any]:
    return {
        "type": "chat",
        "request_id": request_id,
        "messages": [{"role": "user", "content": content}],
        "stream": stream,
    }


class HostTestCase(unittest.TestCase):
    """带临时插件目录的基类。"""

    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-plugin-test-")
        self.tmp_root = Path(self._tmp.name)
        self.plugins_dir = self.tmp_root / "plugins"
        self.plugins_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make_good_plugin(self, directory: str = "good", *, plugin_id: str = "good", prefix: str = "[good] ") -> Path:
        return make_good_plugin(self.plugins_dir, directory, plugin_id=plugin_id, prefix=prefix)


def assert_no_log_leak(case: unittest.TestCase, run: HostRun) -> None:
    """stdout 只能是帧。这条断言在多个测试里复用。"""
    for line in run.out_text.splitlines():
        if not line.strip():
            continue
        case.assertTrue(line.lstrip().startswith("{"), f"stdout 混进了非帧内容: {line!r}")
        json.loads(line)
