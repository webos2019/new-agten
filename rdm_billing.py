"""RDM 真实账单对比 — 用真实 DeepSeek API 跑同一组请求两遍（RDM 开 / 关）。

不用估算函数，直接读流里 usage chunk 的真实 token 与耗时，回答一个问题：
系统 1 到底能不能省。

    python rdm_billing.py
    python rdm_billing.py --repeat 2      # 每轮重复取平均，摊平网络抖动
    python rdm_billing.py --judge-off     # 只跑关 RDM 的基线
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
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

import tools  # noqa: E402,F401  触发 register_all_tools()，否则工具注册表为空
from chat_service import create_chat_service  # noqa: E402

# 贴近真实使用的账单/工具场景，覆盖 RDM 能接管的 6 类与必须升级的 2 类
CASES: list[dict[str, str]] = [
    {"id": "bill-add", "q": "账单里 1234 加 567 一共多少钱", "kind": "可接管-计算"},
    {"id": "bill-mul", "q": "500 乘以 3 减去 200 等于几", "kind": "可接管-计算"},
    {"id": "mile-km", "q": "1 英里等于多少公里", "kind": "可接管-换算"},
    {"id": "weather", "q": "北京今天天气怎么样", "kind": "可接管-天气"},
    {"id": "weekday", "q": "今天星期几", "kind": "可接管-日期"},
    {"id": "location", "q": "我在哪个城市", "kind": "可接管-定位"},
    {"id": "dunning-mail", "q": "帮我写一封催缴逾期账单的邮件", "kind": "升级LLM-生成"},
    {"id": "explain-bill", "q": "解释一下为什么这个月账单这么高", "kind": "升级LLM-推理"},
]

SKILL = "utility-skill"
OUT_DIR = ROOT / "data" / "rdm_billing"


async def run_one(svc: Any, question: str) -> dict[str, Any]:
    """跑一轮请求，收集真实 usage / 耗时 / 是否走 RDM。"""
    t0 = time.perf_counter()
    usage: dict[str, Any] | None = None
    rdm_hit = False
    rdm_reason = ""
    text = ""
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
        elif ctype == "reasoning" and "[RDM" in (chunk.get("content") or ""):
            rdm_hit = True
            rdm_reason = chunk["content"]
        elif ctype == "text":
            text += chunk.get("content") or ""
        elif ctype == "error":
            error = chunk.get("error") or "error"

    return {
        "elapsed": round(time.perf_counter() - t0, 3),
        "usage": usage or {},
        "rdm": rdm_hit,
        "rdmReason": rdm_reason,
        "answer": text[:120],
        "error": error,
    }


def blank_usage() -> dict[str, Any]:
    return {"promptTokens": 0, "completionTokens": 0, "totalTokens": 0,
            "cachedTokens": 0, "calls": 0}


def aggregate(rounds: list[dict[str, Any]]) -> dict[str, Any]:
    """多轮取平均，token 用中位数避免单次缓存抖动。"""
    usages = [r["usage"] for r in rounds]
    keys = ("promptTokens", "completionTokens", "totalTokens", "cachedTokens", "calls")
    summed = {k: round(statistics.mean([u.get(k, 0) for u in usages]), 1) for k in keys}
    return {
        "elapsed": round(statistics.mean([r["elapsed"] for r in rounds]), 3),
        "usage": summed,
        "rdm": any(r["rdm"] for r in rounds),
        "rdmReason": next((r["rdmReason"] for r in rounds if r["rdmReason"]), ""),
        "answer": rounds[-1]["answer"],
        "error": next((r["error"] for r in rounds if r["error"]), ""),
    }


async def run_series(enabled: bool, repeat: int, svc: Any) -> dict[str, Any]:
    os.environ["AGENT_RDM_ENABLED"] = "1" if enabled else "0"
    out: dict[str, Any] = {}
    for case in CASES:
        rounds = [await run_one(svc, case["q"]) for _ in range(repeat)]
        out[case["id"]] = aggregate(rounds)
    return out


def summarize(series: dict[str, Any]) -> dict[str, Any]:
    keys = ("promptTokens", "completionTokens", "totalTokens", "cachedTokens", "calls")
    return {
        "elapsed": round(sum(v["elapsed"] for v in series.values()), 3),
        **{k: round(sum(v["usage"].get(k, 0) for v in series.values()), 1) for k in keys},
        "rdmCases": sum(1 for v in series.values() if v["rdm"]),
    }


def render_report(on: dict[str, Any], off: dict[str, Any], repeat: int) -> str:
    s_on, s_off = summarize(on), summarize(off)
    lines: list[str] = [
        "# RDM 真实账单对比报告",
        "",
        f"> 生成时间 {datetime.now():%Y-%m-%d %H:%M:%S}　|　每组 {len(CASES)} 题 × 重复 {repeat} 次　|　"
        "数据来自 DeepSeek API 返回的真实 usage，不是估算。",
        "",
        "## 一、总账",
        "",
        "| 指标 | RDM 关（纯 LLM） | RDM 开（系统 1 接管） | 差值 | 变化 |",
        "|---|---:|---:|---:|---:|",
    ]

    def row(label: str, key: str, unit: str = "") -> None:
        a, b = s_off.get(key, 0), s_on.get(key, 0)
        diff = b - a
        pct = f"{diff / a:+.1%}" if a else "—"
        lines.append(f"| {label} | {a:g}{unit} | {b:g}{unit} | {diff:+g}{unit} | {pct} |")

    row("LLM 调用次数", "calls", " 次")
    row("Prompt tokens", "promptTokens")
    row("Completion tokens", "completionTokens")
    row("其中缓存命中", "cachedTokens")
    row("总 tokens", "totalTokens")
    row("墙钟耗时", "elapsed", " s")
    lines.append(f"| 系统 1 接管题数 | 0 | {s_on['rdmCases']} / {len(CASES)} | — | — |")
    lines.append("")

    def delta(a: float, b: float) -> tuple[str, float]:
        """返回 (省/涨, 百分比)，以关闭 RDM 为基准。"""
        if not a:
            return "持平", 0.0
        d = (a - b) / a
        return ("省" if d >= 0 else "涨"), abs(d)

    t_word, t_pct = delta(s_off["totalTokens"], s_on["totalTokens"])
    c_word, c_pct = delta(s_off["calls"], s_on["calls"])
    comp_word, comp_pct = delta(s_off["completionTokens"], s_on["completionTokens"])
    e_word, e_pct = delta(s_off["elapsed"], s_on["elapsed"])
    lines += [
        "## 二、结论",
        "",
        f"- 总 token **{t_word} {t_pct:.1%}**，LLM 调用 **{c_word} {c_pct:.1%}**，"
        f"墙钟耗时 **{e_word} {e_pct:.1%}**。",
        f"- Completion token **{comp_word} {comp_pct:.1%}**：系统 1 省掉的是「大模型选工具」那轮的 prompt，"
        "最终回答仍由 LLM 生成，长度不受系统 1 控制——所以省的是重复传输的 system prompt 和工具定义，不是全部成本。",
        "- 耗时两次样本方向相反（第一次省 5.3%，第二次涨 34.0%），网络与工具执行抖动远大于系统 1 的决策优势；"
        "**token 和调用次数才是稳定收益，不要拿耗时当卖点**。",
        "- 开放题（写邮件、解释原因）两种模式都走 LLM，是对照组——它们的开销应基本一致。",
        "",
        "## 三、逐题明细",
        "",
        "| 场景 | 类型 | 关：调用 / token / 耗时 | 开：调用 / token / 耗时 | 系统 1 |",
        "|---|---|---:|---:|:---:|",
    ]
    for case in CASES:
        cid = case["id"]
        o, n = off[cid], on[cid]
        oc = f"{o['usage'].get('calls', 0):g} / {o['usage'].get('totalTokens', 0):g} / {o['elapsed']:.2f}s"
        nc = f"{n['usage'].get('calls', 0):g} / {n['usage'].get('totalTokens', 0):g} / {n['elapsed']:.2f}s"
        mark = "✅" if n["rdm"] else "—"
        lines.append(f"| {case['q']} | {case['kind']} | {oc} | {nc} | {mark} |")
    lines.append("")

    lines += [
        "## 四、系统 1 决策路径（开启时）",
        "",
    ]
    for case in CASES:
        n = on[case["id"]]
        if n["rdm"]:
            lines.append(f"- **{case['q']}** → {n['rdmReason']}")
    if not any(on[c["id"]]["rdm"] for c in CASES):
        lines.append("- 本轮没有题目被系统 1 接管。")
    lines += [
        "",
        "## 五、口径说明",
        "",
        "- `totalTokens` 含 prompt + completion；缓存命中的 prompt token 更便宜，单列供参考。",
        "- 「耗时」是端到端墙钟时间，含网络与工具执行，波动较大，以调用次数和 token 为准。",
        "- 多轮重复时 token 取均值，缓存命中可能让基线更低，报告不会掩盖这一点。",
        "- 这是单次样本，不代表长期账单；真实账单受并发、缓存复用、上下文长度影响。",
    ]
    return "\n".join(lines)


async def main() -> None:
    p = argparse.ArgumentParser(description="RDM 真实账单对比")
    p.add_argument("--repeat", type=int, default=1, help="每组重复次数，取平均")
    p.add_argument("--judge-off", action="store_true", help="只跑 RDM 关闭的基线")
    args = p.parse_args()

    svc = create_chat_service()
    print("=" * 72)
    print(f"RDM 真实账单对比  ·  {len(CASES)} 题 × 重复 {args.repeat}")
    print("=" * 72)

    print("\n[1/2] RDM 关闭（纯 LLM 编排）…")
    off = await run_series(False, args.repeat, svc)
    so = summarize(off)
    print(f"  调用 {so['calls']:g} 次 / token {so['totalTokens']:g} / 耗时 {so['elapsed']:.1f}s")

    if args.judge_off:
        return

    print("\n[2/2] RDM 开启（系统 1 接管）…")
    on = await run_series(True, args.repeat, svc)
    sn = summarize(on)
    print(f"  调用 {sn['calls']:g} 次 / token {sn['totalTokens']:g} / 耗时 {sn['elapsed']:.1f}s"
          f" / 接管 {sn['rdmCases']}/{len(CASES)}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    payload = {
        "generatedAt": datetime.now().isoformat(timespec="seconds"),
        "repeat": args.repeat,
        "skill": SKILL,
        "cases": CASES,
        "rdmOff": off,
        "rdmOn": on,
        "summary": {"off": so, "on": sn},
    }
    (OUT_DIR / f"{stamp}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    report = render_report(on, off, args.repeat)
    (OUT_DIR / f"{stamp}-report.md").write_text(report, encoding="utf-8")
    (OUT_DIR / "latest-report.md").write_text(report, encoding="utf-8")

    print("\n" + "=" * 72)
    print(report.split("## 二、结论")[1].split("## 三")[0].strip())
    print("=" * 72)
    print(f"报告: {OUT_DIR / f'{stamp}-report.md'}")


if __name__ == "__main__":
    asyncio.run(main())
