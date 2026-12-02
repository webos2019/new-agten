"""开放题对照 — RDM 开/关各跑一次，比较真实回答、token 与耗时。

这两道题系统 1 本来就不该接管（生成类 / 推理类），所以理论上两种模式
应该几乎无差别。本脚本用来验证这一点，并检查回答质量有没有被影响。

    python rdm_open_compare.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv()

import tools  # noqa: E402,F401  触发 register_all_tools()
from chat_service import create_chat_service  # noqa: E402

CASES = [
    ("mail", "帮我写一封催缴逾期账单的邮件"),
    ("explain", "解释一下为什么这个月账单这么高"),
]
SKILL = "utility-skill"
OUT_DIR = ROOT / "data" / "rdm_billing"


async def run_once(svc: Any, question: str, enabled: bool) -> dict[str, Any]:
    os.environ["AGENT_RDM_ENABLED"] = "1" if enabled else "0"
    t0 = time.perf_counter()
    usage: dict[str, Any] | None = None
    text = ""
    reasoning: list[str] = []
    tool_calls: list[str] = []
    error = ""

    async for line in svc.stream_chat({
        "messages": [{"role": "user", "content": question}],
        "skill": SKILL,
    }):
        try:
            chunk = json.loads(line)
        except json.JSONDecodeError:
            continue
        ctype = chunk.get("type")
        if ctype == "usage":
            usage = chunk
        elif ctype == "text":
            text += chunk.get("content") or ""
        elif ctype == "reasoning":
            reasoning.append(chunk.get("content") or "")
        elif ctype == "tool_call":
            tool_calls.append(chunk.get("toolName") or "?")
        elif ctype == "error":
            error = chunk.get("error") or "error"

    return {
        "elapsed": round(time.perf_counter() - t0, 3),
        "usage": usage or {},
        "text": text.strip(),
        "reasoning": reasoning,
        "toolCalls": tool_calls,
        "rdm": any("[RDM" in r for r in reasoning),
        "error": error,
    }


def brief(r: dict[str, Any]) -> str:
    u = r["usage"]
    return (f"调用 {u.get('calls', 0):g} 次 / "
            f"prompt {u.get('promptTokens', 0):g} + completion {u.get('completionTokens', 0):g} "
            f"= {u.get('totalTokens', 0):g} token / {r['elapsed']:.2f}s")


async def main() -> None:
    import argparse

    p = argparse.ArgumentParser(description="开放题 RDM 开/关对照")
    p.add_argument("--swap", action="store_true",
                   help="调换执行顺序（先开、后关），用于排除顺序/缓存带来的偏差")
    args = p.parse_args()

    svc = create_chat_service()
    print("=" * 76)
    order = "先开 → 后关（swap）" if args.swap else "先关 → 后开"
    print(f"开放题对照 · RDM 开 / 关各一次　[{order}]")
    print("=" * 76)

    records: dict[str, dict[str, Any]] = {}
    for cid, q in CASES:
        print(f"\n【{q}】")
        if args.swap:
            on = await run_once(svc, q, enabled=True)
            off = await run_once(svc, q, enabled=False)
        else:
            off = await run_once(svc, q, enabled=False)
            on = await run_once(svc, q, enabled=True)
        records[cid] = {"question": q, "off": off, "on": on}
        print(f"  关：{brief(off)}")
        print(f"  开：{brief(on)}  系统1接管={on['rdm']}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    (OUT_DIR / f"open-{stamp}.json").write_text(
        json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        "# 开放题对照：RDM 开 / 关",
        "",
        f"> {datetime.now():%Y-%m-%d %H:%M:%S}　|　每道题各跑一次，真实 DeepSeek API usage　|　执行顺序：{order}",
        "",
        "这两道题属于生成类 / 推理类，系统 1 设计上就不接管，预期两种模式开销接近。",
        "",
        "## 一、用量对比",
        "",
        "| 题目 | 模式 | 调用 | prompt | completion | 总 token | 耗时 | 系统1 |",
        "|---|---|---:|---:|---:|---:|---:|:---:|",
    ]
    for cid, rec in records.items():
        for label, key in (("关", "off"), ("开", "on")):
            r = rec[key]
            u = r["usage"]
            lines.append(
                f"| {rec['question']} | {label} | {u.get('calls', 0):g} | "
                f"{u.get('promptTokens', 0):g} | {u.get('completionTokens', 0):g} | "
                f"{u.get('totalTokens', 0):g} | {r['elapsed']:.2f}s | "
                f"{'✅' if r['rdm'] else '—'} |"
            )
    lines.append("")

    lines += ["## 二、回答全文", ""]
    for cid, rec in records.items():
        lines += [f"### {rec['question']}", ""]
        for label, key in (("RDM 关", "off"), ("RDM 开", "on")):
            r = rec[key]
            lines.append(f"**{label}**（{brief(r)}）")
            lines.append("")
            lines.append("```text")
            lines.append(r["text"] or "（无文本输出）")
            lines.append("```")
            lines.append("")

    report = "\n".join(lines)
    (OUT_DIR / f"open-{stamp}-report.md").write_text(report, encoding="utf-8")
    if not args.swap:
        (OUT_DIR / "latest-open-report.md").write_text(report, encoding="utf-8")
    print(f"\n报告: {OUT_DIR / f'open-{stamp}-report.md'}")


if __name__ == "__main__":
    asyncio.run(main())
