"""启动 / 收尾实测：真跑 ``python -m jarvis_adapter.main``，再发 SIGTERM。

验证的是 ``main.py`` 的流程编排（读配置 → 发现 → 校验 → 启动 → 等信号 →
stop_all）以及日志落盘，而不是任何单元逻辑。

用法::

    .venv/bin/python scripts/verify_startup.py
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

CORE = Path(__file__).resolve().parent.parent


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="Jarvis-startup-"))
    log_file = work / "run.log"
    conf = work / "config.toml"
    conf.write_text(
        textwrap.dedent(
            f"""\
            [core.behavior]
            max_reply_chars = 300

            [core.Jarvis]
            base_url = "http://127.0.0.1:1"   # 故意指一个没人听的端口
            connect_timeout_seconds = 1
            timeout_seconds = 2
            max_retries = 0

            [core.logging]
            level = "INFO"
            file = "{log_file}"

            [adapters.qq]
            enabled = true
            bind = "127.0.0.1"
            port = 16241
            access_token = "startup-token"
            bot_self_id = "10001"
            """
        ),
        encoding="utf-8",
    )

    print("$ python -m jarvis_adapter.main --config config.toml")
    proc = subprocess.Popen(
        [sys.executable, "-m", "jarvis_adapter.main", "--config", str(conf)],
        cwd=str(CORE),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={**os.environ, "PYTHONPATH": str(CORE)},
    )
    try:
        # 给它时间起完（QQ 插件要等 hypercorn bind，约 2s）
        time.sleep(4.0)
        assert proc.poll() is None, "进程提前退出了"
        print("\n--- 已运行 4s，发 SIGTERM ---")
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=15)
    except Exception:
        proc.kill()
        out, _ = proc.communicate()
        raise

    print(out.rstrip())
    print(f"\n--- 退出码: {proc.returncode} ---")
    print(f"\n--- 日志文件 {log_file.name} ---")
    print(log_file.read_text(encoding="utf-8").rstrip() if log_file.exists() else "(没生成)")

    checks = [
        ("进程正常退出（0）", proc.returncode == 0),
        ("启动插件 qq", "插件已启动 qq" in out),
        ("探活失败但继续启动", "探活失败" in out and "继续启动" in out),
        ("收到停止信号", "收到停止信号" in out),
        ("插件已停", "全部插件已停止" in out),
        ("日志文件已落盘", log_file.exists() and log_file.stat().st_size > 0),
    ]
    print("\n" + "=" * 56)
    for name, ok in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    ok_count = sum(1 for _, ok in checks if ok)
    print(f"  {ok_count}/{len(checks)} 通过")
    print("=" * 56)
    return 0 if ok_count == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
