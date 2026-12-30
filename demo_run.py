#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
演示按钮验证脚本 —— 不依赖 API Key，纯标准库即可运行。

做三件事：
  1. 检查服务是否在跑（可加 --start 自动拉起）
  2. 逐个调用 /api/demo 和 /api/demo/viz，把 NDJSON 流拆开打印
  3. 把 viz 脚本展开成"每一步画什么"的可读预览，并打开浏览器

用法：
    python demo_run.py                # 验证两个演示端点
    python demo_run.py --start        # 服务没起时自动拉起
    python demo_run.py --no-browser   # 不自动打开浏览器
    python demo_run.py --only viz     # 只跑可视化演示
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE = "http://127.0.0.1:8000"
_DEFAULT_PY = Path.home() / ".workbuddy/binaries/python/envs/default/Scripts/python.exe"


def _pick_python() -> str:
    """挑一个真正装了 fastapi 的解释器，找不到就退回当前解释器。"""
    for cand in (sys.executable, str(_DEFAULT_PY)):
        if not cand or not os.path.isfile(cand):
            continue
        try:
            r = subprocess.run([cand, "-c", "import fastapi"], capture_output=True, timeout=20)
            if r.returncode == 0:
                return cand
        except Exception:
            continue
    return sys.executable


PY = _pick_python()

TYPE_LABEL = {
    "start": "🟢 START",
    "reasoning": "💭 推理",
    "tool_call": "🔧 工具调用",
    "tool_result": "📊 工具结果",
    "agent_step_start": "🚀 步骤开始",
    "agent_step_end": "🏁 步骤结束",
    "text": "💬 回复",
    "done": "✅ DONE",
    "error": "❌ 错误",
}


def check_server() -> bool:
    try:
        with urllib.request.urlopen(BASE + "/", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def start_server() -> bool:
    """用项目专用解释器后台拉起服务"""
    if not os.path.isfile(PY):
        print(f"  ✗ 找不到解释器: {PY}")
        return False
    print(f"  · 启动服务: {PY} app.py")
    subprocess.Popen(
        [PY, "app.py"],
        cwd=str(ROOT),
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )
    for _ in range(30):
        time.sleep(1)
        if check_server():
            return True
    return False


def post_stream(endpoint: str):
    """POST 端点，返回 NDJSON chunk 列表"""
    req = urllib.request.Request(
        BASE + endpoint,
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    chunks = []
    with urllib.request.urlopen(req, timeout=30) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                chunks.append(json.loads(line))
            except json.JSONDecodeError:
                chunks.append({"type": "?", "raw": line})
    return chunks


def print_chunks(chunks):
    for c in chunks:
        t = c.get("type", "?")
        label = TYPE_LABEL.get(t, f"❔ {t}")
        if t == "text":
            body = c.get("content", "")
            if len(body) > 160:
                body = body[:160] + " …(截断)"
            print(f"  {label}: {body}")
        elif t == "reasoning":
            print(f"  {label}: {c.get('content', '')}")
        elif t == "tool_call":
            print(f"  {label}: {c.get('toolName')}({json.dumps(c.get('toolArgs', {}), ensure_ascii=False)})")
        elif t == "tool_result":
            print(f"  {label}: {c.get('toolName')} → {str(c.get('toolResult', ''))[:80]}")
        elif t == "done":
            print(f"  {label}")
        elif t == "start":
            print(f"  {label}: messageId={c.get('messageId')}")
        else:
            print(f"  {label}: {json.dumps(c, ensure_ascii=False)[:120]}")


def preview_viz(chunks):
    """从 text chunk 里抽出 ```viz 脚本，展开成步骤预览"""
    text = "".join(c.get("content", "") for c in chunks if c.get("type") == "text")
    m = re.search(r"```viz\s*\n(.*?)\n```", text, re.S)
    if not m:
        print("\n  ⚠ 回复里没有找到 ```viz 脚本块")
        return
    try:
        script = json.loads(m.group(1))
    except json.JSONDecodeError as e:
        print(f"\n  ⚠ viz 脚本 JSON 解析失败: {e}")
        return

    print(f"\n  📐 脚本预览: kind={script.get('kind')} title={script.get('title')}")
    seen_nodes, seen_edges = set(), set()
    for i, step in enumerate(script.get("steps", []), 1):
        nodes = step.get("nodes", [])
        edges = step.get("edges", [])
        for n in nodes:
            seen_nodes.add(n.get("id"))
        for e in edges:
            seen_edges.add((e.get("from"), e.get("to")))
        hl = step.get("highlight", [])
        print(f"  ── 第 {i} 步: {step.get('say', '')}")
        if nodes:
            desc = []
            for n in nodes:
                desc.append(f"{n.get('label')}@{n.get('col')},{n.get('row')}")
            print(f"       新增节点: {', '.join(desc)}")
        if edges:
            desc = []
            for e in edges:
                desc.append(f"{e.get('from')}→{e.get('to')}")
            print(f"       新增连线: {', '.join(desc)}")
        if hl:
            print(f"       高亮: {', '.join(hl)}")
    print(f"  ── 累计: {len(seen_nodes)} 个节点 / {len(seen_edges)} 条连线")


def run_demo(name: str, endpoint: str, show_viz: bool = False):
    print(f"\n{'=' * 62}")
    print(f"  {name}   POST {endpoint}")
    print("=" * 62)
    try:
        chunks = post_stream(endpoint)
    except urllib.error.HTTPError as e:
        print(f"  ✗ HTTP {e.code}: {e.reason}")
        return False
    except Exception as e:
        print(f"  ✗ 请求失败: {type(e).__name__}: {e}")
        return False
    if not chunks:
        print("  ✗ 没有收到任何数据块")
        return False
    print_chunks(chunks)
    if show_viz:
        preview_viz(chunks)
    types = [c.get("type") for c in chunks]
    ok = "start" in types and "done" in types and "error" not in types
    print(f"\n  {'✓ 通过' if ok else '✗ 异常'} — 共 {len(chunks)} 块: {' → '.join(types)}")
    return ok


def main():
    ap = argparse.ArgumentParser(description="演示按钮验证脚本")
    ap.add_argument("--start", action="store_true", help="服务未运行时自动拉起")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--only", choices=["trace", "viz"], help="只跑其中一个演示")
    args = ap.parse_args()

    print("=" * 62)
    print("  对话可视化 · 演示按钮验证")
    print("=" * 62)

    if not check_server():
        if args.start:
            print("\n  服务未运行，尝试拉起…")
            if not start_server():
                print("  ✗ 启动失败，请手动运行: python app.py")
                return 1
            print("  ✓ 服务已就绪")
        else:
            print(f"\n  ✗ 服务未运行。先启动它：")
            print(f"      cd {ROOT}")
            print(f'      "{PY}" app.py')
            print("    或者加 --start 参数让我自动拉起。")
            return 1
    else:
        print("\n  ✓ 服务在线")

    results = []
    if args.only in (None, "trace"):
        results.append(run_demo("① 推理链路演示", "/api/demo"))
    if args.only in (None, "viz"):
        results.append(run_demo("② 可视化讲解演示", "/api/demo/viz", show_viz=True))

    print("\n" + "=" * 62)
    print(f"  结果: {sum(results)}/{len(results)} 通过")
    print("=" * 62)

    if not args.no_browser:
        print("\n  🌐 打开浏览器，在对话视图底部点「🎨 演示可视化讲解」亲自看动画…")
        webbrowser.open(BASE + "/")

    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
