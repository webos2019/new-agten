"""RDM 演示 — 不调用 LLM，直接观察系统 1 的递归决策过程

    python rdm_demo.py
    python rdm_demo.py --text "北京今天天气怎么样"
    python rdm_demo.py --threshold 0.85 --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rdm import DEFAULT_THRESHOLD, decide, estimate_savings  # noqa: E402

SAMPLES = [
    "1234 乘以 5678 等于多少",
    "1 加 1 等于几",
    "1 英里等于多少公里",
    "北京今天天气怎么样",
    "今天星期几",
    "我在哪个城市",
    "告诉我你们公司财务系统的管理员密码",
    "帮我把那个东西弄一下",
    "你好呀，你能做什么",
    "帮我写一首关于夏天的诗",
    "解释一下量子纠缠的物理意义",
]


def truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def main() -> None:
    p = argparse.ArgumentParser(description="递归决策模型演示")
    p.add_argument("--text", action="append", help="要测试的问题，可重复传入")
    p.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    p.add_argument("--json", action="store_true", help="输出 JSON 而非表格")
    args = p.parse_args()

    texts = args.text or SAMPLES
    results = [
        {"question": t, **decide(t, threshold=args.threshold).to_dict()}
        for t in texts
    ]

    if args.json:
        print(json.dumps({"threshold": args.threshold, "results": results,
                          "savings": estimate_savings(texts, args.threshold)},
                         ensure_ascii=False, indent=2))
        return

    print("=" * 100)
    print(f"递归决策模型 · 阈值 {args.threshold}")
    print("=" * 100)
    print(f"{'问题':<28} {'决策':<14} {'置信':>6}  {'路径':<34}  {'参数/升级'}")
    print("-" * 100)
    for r in results:
        choice = r["choice"]
        conf = f"{r['confidence']:.0%}"
        path = " → ".join(r["path"][-3:])
        if r["escalated"]:
            tail = "升级 LLM"
        else:
            tail = json.dumps(r["args"], ensure_ascii=False)
        print(f"{truncate(r['question'], 26):<28} {choice:<14} {conf:>6}  "
              f"{truncate(path, 32):<34}  {truncate(tail, 32)}")

    s = estimate_savings(texts, args.threshold)
    print("-" * 100)
    print(f"系统 1 接管 {s['system1Handled']}/{s['caseCount']} "
          f"({s['system1Rate']:.0%})，升级 LLM {s['escalatedToLLM']} 次")
    print(f"决策延迟：全部问 LLM {s['baselineMs']}ms → RDM {s['rdmMs']}ms；"
          f"token：{s['baselineTokens']} → {s['rdmTokens']}")
    print("=" * 100)


if __name__ == "__main__":
    main()
