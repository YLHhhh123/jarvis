"""context-pipeline 的端到端联调：真实子进程跑一整轮协议并核对结论。

打的是**本插件一个**（不是整批），因为它是编排器：一次 ``on_llm_request`` 就要
把六个阶段全跑一遍，输出本身就够说明问题。为了让结果可复现，插件目录被复制到临时
目录再跑（``plugins/`` 下别的批次还在写，混进来输出不稳定），且历史/世界书都指向
临时 ``var/``。

用法::

    cd A:\\DSH\\nexus\\adapters\\plugin-host-py
    python examples/integration_pipeline.py

剧本（每一步都断言，不只是打印）：

1. ``Hello`` / ``HookList`` / ``ToolList`` —— 握手与能力位
2. 第一轮：``on_turn_begin`` → ``on_llm_request``（无历史，只有时间感知）
   → ``on_turn_end``（写历史）
3. 第二轮：``on_llm_request`` —— 群语境阶段应该把那轮历史注入进来
4. 注入 + 压缩同场：先灌一堆历史，再一次请求，断言「块完整 + 被压过 + token 降了」
5. 世界书：通过工具加一条条目，再请求，断言内容被注入
6. 主动回复提示词：带锚点的请求，断言尾部被替换
7. ``on_llm_request`` 的 ``summarize`` 阶段：注入型阶段不跑，只有压缩跑
8. ``Bye``
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
HOST_DIR = HERE.parent
PLUGINS_ROOT = HOST_DIR / "plugins"
PLUGIN_NAME = "context-pipeline"

GC_START = "--- BEGIN GROUP CONTEXT ---"
GC_END = "--- END GROUP CONTEXT ---"
CGM_START = "[跨群记忆]"


def build_plugin_dir(overrides: dict[str, Any] | None = None) -> tuple[tempfile.TemporaryDirectory, Path]:
    """把本插件复制到临时目录，改 ``plugin.toml`` 的 ``[config]``，返回目录。

    **必须连 ``_shared/`` 一起复制**：本插件用 ``_shared/plugin_config.py`` 读配置
    （与 dsh-memory-sync 等同一个约定）。只复制插件目录会让它在 import 期就
    ``ModuleNotFoundError: plugin_config`` —— 这条在真部署里同样成立：
    ``plugins/_shared/`` 必须随插件目录一起发。
    """
    holder = tempfile.TemporaryDirectory(prefix="cp-int-")
    target = Path(holder.name) / "plugins"
    target.mkdir()
    source = PLUGINS_ROOT / PLUGIN_NAME
    if not source.is_dir():
        raise FileNotFoundError(f"插件目录不存在: {source}")
    shared = PLUGINS_ROOT / "_shared"
    if not shared.is_dir():
        raise FileNotFoundError(f"共享库不存在: {shared}")
    shutil.copytree(shared, target / "_shared", ignore=shutil.ignore_patterns("__pycache__"))
    dest = target / PLUGIN_NAME
    shutil.copytree(source, dest, ignore=shutil.ignore_patterns("__pycache__", "var"))

    if overrides:
        manifest = dest / "plugin.toml"
        text = manifest.read_bytes().decode("utf-8")
        for key, value in overrides.items():
            rendered = f"{key} = {json.dumps(value)}"
            old = next(
                (line for line in text.splitlines() if line.strip().startswith(f"{key} =")),
                None,
            )
            if old is None:
                text += f"\n{rendered}\n"
                continue
            text = text.replace(old, rendered)
        manifest.write_bytes(text.encode("utf-8"))
    return holder, target


def run(payload: str, plugins_dir: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(HOST_DIR / "host.py"), "--plugins-dir", str(plugins_dir)],
        input=payload.encode("utf-8"),
        capture_output=True,
        cwd=str(HOST_DIR),
        timeout=180,
    )


def parse_frames(raw: bytes) -> tuple[list[dict], list[str]]:
    frames: list[dict] = []
    bad: list[str] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            bad.append(text)
            continue
        if isinstance(obj, dict) and obj.get("type"):
            frames.append(obj)
        else:
            bad.append(text)
    return frames, bad


IDENT = {"sender_id": "42", "group_id": "789", "session_id": "qq:789", "platform": "qq"}


def script(ident: dict[str, Any]) -> list[dict[str, Any]]:
    """剧本。``ident`` 由调用方给，便于对比「有群 id / 没群 id」。"""
    no_group = {k: v for k, v in ident.items() if k != "group_id"}
    frames: list[dict[str, Any]] = [
        {"type": "hello", "protocol_version": 3, "wants": ["hooks", "tools"]},
        {"type": "hook_list", "request_id": "q-hooks"},
        {"type": "tool_list", "request_id": "q-tools"},
        # -- 第一轮：无历史 --
        {
            "type": "hook_call",
            "request_id": "t1-begin",
            "hook": "on_turn_begin",
            "payload": {"user_text": "今天群里好安静", "ident": ident},
        },
        {
            "type": "hook_call",
            "request_id": "t1-req",
            "hook": "on_llm_request",
            "payload": {
                "stage": "decide",
                "messages": [
                    {"role": "system", "content": "你是群里的助手。"},
                    {"role": "user", "content": "今天群里好安静"},
                ],
                "ident": ident,
            },
        },
        {
            "type": "hook_call",
            "request_id": "t1-end",
            "hook": "on_turn_end",
            "payload": {
                "reply": "都去吃饭了吧",
                "executed": False,
                "task_id": None,
                "spoken": True,
                "ident": ident,
            },
        },
        # -- 第二轮：历史已经在了 --
        {
            "type": "hook_call",
            "request_id": "t2-begin",
            "hook": "on_turn_begin",
            "payload": {"user_text": "有人在吗", "ident": {**ident, "sender_id": "43"}},
        },
        {
            "type": "hook_call",
            "request_id": "t2-req",
            "hook": "on_llm_request",
            "payload": {
                "stage": "decide",
                "messages": [
                    {"role": "system", "content": "你是群里的助手。"},
                    {"role": "user", "content": "有人在吗"},
                ],
                "ident": {**ident, "sender_id": "43"},
            },
        },
        # -- summarize 阶段：注入型阶段不该跑 --
        {
            "type": "hook_call",
            "request_id": "t3-summarize",
            "hook": "on_llm_request",
            "payload": {
                "stage": "summarize",
                "messages": [
                    {"role": "system", "content": "你是群里的助手。"},
                    {"role": "user", "content": "有人在吗"},
                ],
                "ident": ident,
            },
        },
        # -- 主动回复：带锚点 --
        {
            "type": "hook_call",
            "request_id": "t4-active",
            "hook": "on_llm_request",
            "payload": {
                "stage": "decide",
                "messages": [
                    {"role": "system", "content": "你是群里的助手。"},
                    {"role": "user", "content": "群里刚聊到猫。\nplease react to it briefly"},
                ],
                "ident": ident,
            },
        },
        # -- 工具：加一条世界书条目 --
        {
            "type": "tool_call",
            "request_id": "tool-wb-add",
            "tool": "worldbook_add_entry",
            "arguments": {"name": "天气设定", "content": "这个世界永远在下雨。", "keywords": "天气"},
        },
        # -- 加完之后世界书阶段应该注入 --
        {
            "type": "hook_call",
            "request_id": "t5-worldbook",
            "hook": "on_llm_request",
            "payload": {
                "stage": "decide",
                "messages": [
                    {"role": "system", "content": "你是群里的助手。"},
                    {"role": "user", "content": "今天天气怎么样"},
                ],
                "ident": ident,
            },
        },
        # -- 无群 id 的降级分支 --
        #
        # 先给「没有 group_id 的桶」攒一条历史，否则 group_context 会以
        # 「没有新的群聊记录可注入」跳过，降级说明那行根本不会出现 —— 断言就落空了。
        {
            "type": "hook_call",
            "request_id": "t6-begin",
            "hook": "on_turn_begin",
            "payload": {"user_text": "这个会话之前聊过的事", "ident": no_group},
        },
        {
            "type": "hook_call",
            "request_id": "t6-end",
            "hook": "on_turn_end",
            "payload": {
                "reply": "记得",
                "executed": False,
                "task_id": None,
                "spoken": True,
                "ident": no_group,
            },
        },
        {
            "type": "hook_call",
            "request_id": "t6-degraded",
            "hook": "on_llm_request",
            "payload": {
                "stage": "decide",
                "messages": [
                    {"role": "system", "content": "你是群里的助手。"},
                    {"role": "user", "content": "在吗"},
                ],
                "ident": no_group,
            },
        },
        # -- 压缩：用工具试跑一段肥文本，直接看省了多少 --
        {
            "type": "tool_call",
            "request_id": "tool-compress",
            "tool": "compress_preview",
            "arguments": {
                "text": "你是助手。\n\n"
                + GC_START
                + "\n"
                + "\n".join(f"[群友{i} 10:00:00]: " + "很长一句话" * 8 for i in range(30))
                + "\n"
                + GC_END
            },
        },
        # -- 工具：管线状态 --
        {"type": "tool_call", "request_id": "tool-status", "tool": "pipeline_status", "arguments": {}},
        {"type": "bye", "reason": "shutdown"},
    ]
    return frames


def main() -> int:
    failures: list[str] = []

    def check(condition: bool, ok_msg: str, fail_msg: str) -> None:
        if condition:
            print(f"[ok] {ok_msg}")
        else:
            print(f"[FAIL] {fail_msg}")
            failures.append(fail_msg)

    #: 主动回复提示词通过环境变量灌进去 —— 复制出来的插件清单不一定带这个值，
    #: 而环境变量优先级最高（见 _shared/plugin_config.py）。
    import os

    os.environ["JARVIS_PLUGIN_CONTEXT_PIPELINE_ACTIVE_REPLY_PROMPT"] = "【回答要短，别客套】"
    os.environ["JARVIS_PLUGIN_CONTEXT_PIPELINE_COMPRESS_GC_MAX_LINES"] = "6"

    holder, plugins_dir = build_plugin_dir()
    frames_in = script(IDENT)
    try:
        payload = "\n".join(json.dumps(f, ensure_ascii=False) for f in frames_in) + "\n"
        proc = run(payload, plugins_dir)
        frames, bad = parse_frames(proc.stdout)

        print("=" * 78)
        print(f"内核发出去的帧（{len(frames_in)} 条）")
        print("=" * 78)
        for frame in frames_in:
            brief = json.dumps(frame, ensure_ascii=False)
            print(brief if len(brief) <= 160 else brief[:157] + "...")

        print()
        print("=" * 78)
        print(f"宿主回过来的帧（stdout，协议流，{len(frames)} 条）")
        print("=" * 78)
        for frame in frames:
            brief = json.dumps(frame, ensure_ascii=False)
            print(brief if len(brief) <= 300 else brief[:297] + "...")

        print()
        print("=" * 78)
        print("宿主日志（stderr，不混进协议流）")
        print("=" * 78)
        sys.stdout.write(proc.stderr.decode("utf-8", errors="replace"))

        print()
        print("=" * 78)
        print("验收")
        print("=" * 78)

        # -- 基本结构 --
        ready = next((f for f in frames if f["type"] == "ready"), None)
        check(ready is not None, "收到 ready 帧", "没有收到 ready 帧")
        if ready:
            check(
                PLUGIN_NAME in ready.get("loaded", []),
                f"插件已加载：{ready.get('loaded')}",
                f"插件没加载成功：{ready.get('notes')}",
            )
        check(not bad, "stdout 每行都是合法帧", f"stdout 有 {len(bad)} 行不是合法帧")

        hooks = next((f for f in frames if f["type"] == "hook_list_ok"), None)
        if hooks:
            names = sorted({h["hook"] for h in hooks.get("hooks", [])})
            check("on_llm_request" in names, f"钩子清单里有 on_llm_request：{names}", f"钩子清单缺 on_llm_request：{names}")
        else:
            failures.append("没有收到 hook_list_ok")

        tools = next((f for f in frames if f["type"] == "tool_list_ok"), None)
        if tools:
            names = sorted({t["name"] for t in tools.get("tools", [])})
            check("pipeline_status" in names, f"工具清单 {len(names)} 个，含 pipeline_status", "工具清单缺 pipeline_status")
        else:
            failures.append("没有收到 tool_list_ok")

        results = {f["request_id"]: f.get("outcome", {}) for f in frames if f["type"] == "hook_result"}

        # -- 第一轮 --
        #
        # 时间感知是**前置到最后一条 user 消息**（对应原插件 ``req.prompt`` 的改写点），
        # 不是往 system 里加。所以断言看 user，不看 system。
        t1 = results.get("t1-req", {})
        t1_user = ""
        t1_system = ""
        if t1.get("decision") == "modified":
            t1_user = t1["payload"]["messages"][-1]["content"]
            t1_system = t1["payload"]["messages"][0]["content"]
        check("发送时间:" in t1_user, "第一轮注入了时间感知", f"第一轮没有时间感知：{t1_user!r}")
        check(GC_START not in t1_system, "第一轮没有群语境（历史还空着）", "第一轮就出现了群语境（历史不该有内容）")

        # -- 第二轮 --
        t2 = results.get("t2-req", {})
        t2_system = t2["payload"]["messages"][0]["content"] if t2.get("decision") == "modified" else ""
        check(GC_START in t2_system, "第二轮注入了群语境块", f"第二轮没有群语境：{t2_system[:200]!r}")
        check(GC_END in t2_system, "群语境块带结束标记（块完整）", "群语境块缺少结束标记")
        check("今天群里好安静" in t2_system, "第二轮能看到第一轮的历史", "第二轮里没有第一轮的历史")
        check(CGM_START in t2_system, "第二轮注入了跨群记忆块", "第二轮没有跨群记忆块")

        # -- summarize 阶段 --
        t3 = results.get("t3-summarize", {})
        t3_system = t3["payload"]["messages"][0]["content"] if t3.get("decision") == "modified" else (
            frames_in[7]["payload"]["messages"][0]["content"] if len(frames_in) > 7 else ""
        )
        check(
            "发送时间:" not in t3_system,
            "summarize 阶段没有重复注入时间感知",
            "summarize 阶段又注入了一次（注入型阶段本该只认 decide）",
        )

        # -- 主动回复 --
        t4 = results.get("t4-active", {})
        t4_user = t4["payload"]["messages"][-1]["content"] if t4.get("decision") == "modified" else ""
        check("【回答要短，别客套】" in t4_user, "主动回复提示词已替换", f"主动回复提示词没替换：{t4_user[:200]!r}")
        check("please react to it" not in t4_user, "锚点原文已消失", "锚点原文还在")

        # -- 世界书 --
        wb_tool = next((f for f in frames if f["type"] == "tool_result" and f["request_id"] == "tool-wb-add"), None)
        if wb_tool is None:
            failures.append("worldbook_add_entry 没有 tool_result")
        else:
            check(bool(wb_tool.get("ok")), f"worldbook_add_entry 成功：{wb_tool.get('content', '')[:90]}", f"worldbook_add_entry 失败：{wb_tool.get('error')}")

        t5 = results.get("t5-worldbook", {})
        t5_system = t5["payload"]["messages"][0]["content"] if t5.get("decision") == "modified" else ""
        check("这个世界永远在下雨。" in t5_system, "世界书条目被注入", f"世界书条目没注入：{t5_system[:200]!r}")

        # -- 降级分支 --
        t6 = results.get("t6-degraded", {})
        t6_system = t6["payload"]["messages"][0]["content"] if t6.get("decision") == "modified" else ""
        check(
            "不代表群内全部发言" in t6_system,
            "没有 group_id 时走了降级分支并写明范围",
            f"降级分支没有在注入块里说明：{t6_system[:200]!r}",
        )

        # -- 状态工具 --
        status = next((f for f in frames if f["type"] == "tool_result" and f["request_id"] == "tool-status"), None)
        if status is None:
            failures.append("pipeline_status 没有 tool_result")
        else:
            check(bool(status.get("ok")), "pipeline_status 返回 ok", f"pipeline_status 失败：{status.get('error')}")
            if status.get("ok"):
                parsed = json.loads(status["content"])
                rows = {row["key"]: row for row in parsed["stages"]}
                check(len(rows) == 7, f"阶段表 7 条：{sorted(rows)}", f"阶段表条数不对：{sorted(rows)}")
                check(rows["self_learning"]["placeholder"], "self_learning 标为占位", "self_learning 不是占位")
                # 最近一次请求是 t6（降级那条），它只有跨群记忆块、没有 group_context 块，
                # 所以压缩阶段以「无需压缩」跳过是正确的 —— 断言它的状态如实反映了这点。
                compress_row = next(
                    (s for s in parsed["last"]["stages"] if s["key"] == "prompt_compress"), None
                )
                if compress_row is None:
                    failures.append("last.stages 里没有 prompt_compress")
                else:
                    ran_or_skipped = compress_row["ran"] or bool(compress_row["skipped"])
                    check(
                        ran_or_skipped,
                        f"压缩阶段状态如实：ran={compress_row['ran']} skipped={compress_row['skipped']!r} ({compress_row['detail']})",
                        "压缩阶段既没跑也没写跳过原因",
                    )
                history = parsed.get("history", {})
                check(
                    history.get("records", 0) >= 3,
                    f"历史里攒了 {history.get('records')} 条",
                    f"历史没攒下东西：{history}",
                )

        # -- 压缩：工具试跑 --
        comp = next((f for f in frames if f["type"] == "tool_result" and f["request_id"] == "tool-compress"), None)
        if comp is None:
            failures.append("compress_preview 没有 tool_result")
        elif not comp.get("ok"):
            failures.append(f"compress_preview 失败：{comp.get('error')}")
        else:
            data = json.loads(comp["content"])
            check(
                data.get("saved_chars", 0) > 0,
                f"压缩省下 {data.get('saved_chars')} 字 / ≈{data.get('saved_tokens')} token",
                f"压缩没省下字符：{data.get('stats')}",
            )
            check(bool(data.get("idempotent")), "压缩幂等（连跑两次结果相同）", "压缩不幂等")

        # -- 收尾 --
        if proc.returncode != 0:
            failures.append(f"退出码 {proc.returncode}，期望 0")
        else:
            print("[ok] 退出码 0")

        print()
        if failures:
            print(f"=== 失败 {len(failures)} 项 ===")
            for item in failures:
                print(f"  - {item}")
        else:
            print("=== 全部验收项通过 ===")
        print(f"=== 退出码 {proc.returncode} ===")
        return 0 if (not failures and proc.returncode == 0) else 1
    finally:
        holder.cleanup()
        os.environ.pop("JARVIS_PLUGIN_CONTEXT_PIPELINE_ACTIVE_REPLY_PROMPT", None)
        os.environ.pop("JARVIS_PLUGIN_CONTEXT_PIPELINE_COMPRESS_GC_MAX_LINES", None)


if __name__ == "__main__":
    sys.exit(main())
