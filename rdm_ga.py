"""RDM + GA — 用遗传算法进化 RDM 的规则权重、关键词与置信阈值。

设计取舍
--------
1. **不改 rdm.py**。RDM 是线上链路，直接在模块常量上试错太危险。
   这里把 rdm 的规则当「基础基因组」，渲染出一棵独立的决策树，
   通过 `rdm.decide(text, tree=...)` 的注入点评估。
2. **只做减法，不做加法**。基因只能「关闭某个关键词」和「调权重」，
   不允许 GA 自己发明新词。自由加词是过拟合的高速公路——它会往规则里塞
   「的」「了」「吗」去刷分，搜出来的东西人能读但没法审。
3. **适应度二值化 + 边界梯度**。主项是每题判对/判错，不做部分分；
   另加一个封顶在决策边界上的部分分（见 `shaped_score`），因为纯二值适应度
   在「要同时改两个基因才越线」的样本上没有梯度，GA 会原地打转。
   部分分只奖励「往边界靠近」，越过边界后继续加码不再得分——否则等于悬赏抬权重。
   工具题额外校验参数（算式必须算出同一个数、单位方向必须对、城市必须对），
   防止「选对了工具但参数抽错」被算成正确。
4. **留出集**。GA 只看 train，holdout 只在最后报告里出现。
   样本量小，这份报告的作用是「发现方向」而不是「证明提升」。
5. **饱和检测**。平滑分有上限（1.0）。末代全体封顶且准确率没涨时，
   适应度对权重已经没有梯度，最优个体是从一群等分个体里随便挑的——
   这时报告会明确写「不可采用」，免得有人照着噪声去改线上配置。

跑法
----
    python rdm_ga.py
    python rdm_ga.py --pop 60 --gen 40 --seed 7
    python rdm_ga.py --json
"""

from __future__ import annotations

import argparse
import copy
import json
import random
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import rdm  # noqa: E402
from tools.calculator import parse_math_expression  # noqa: E402

OUT_DIR = ROOT / "data" / "rdm_ga"

# ─── 基因边界 ────────────────────────────────────────────

WEIGHT_MIN, WEIGHT_MAX = 0.50, 1.80
THRESHOLD_MIN, THRESHOLD_MAX = 0.55, 0.88
# 平滑项在适应度里的权重。准确率是主导项，平滑项只负责提供梯度。
SMOOTH_WEIGHT = 0.12

# 节点 → 基础规则（直接引用 rdm 的常量，保持单一事实源）
BASE_RULES: dict[str, list[rdm.Rule]] = {
    "needs_tool": rdm.R_ROOT,
    "modality": rdm.R_MODALITY,
    "realtime": rdm.R_REALTIME,
    "response_mode": rdm.R_RESPONSE,
}

# ─── 评估集 ──────────────────────────────────────────────
# split: train 供 GA 搜索，holdout 只在报告里出现。
# check: 工具题额外校验参数。
# 刻意混入两类互相拉扯的样本：
#   a) 单信号但意图明确的（「3 加 5」「几点了」）——现状因置信 0.55 < 0.72 而误升级；
#   b) 含时间词但根本不需要工具的（「今天心情不太好」）——降阈值就会误接管。
# 只有同时照顾两边才算真的变好。

CASES: list[dict[str, Any]] = [
    # ── 计算 ──
    {"id": "calc-1", "text": "1234 乘以 5678 等于多少", "expect": "calculator",
     "check": {"kind": "calc", "expr": "1234*5678"}, "split": "train"},
    {"id": "calc-2", "text": "500 加 300 减 200 等于几", "expect": "calculator",
     "check": {"kind": "calc", "expr": "500+300-200"}, "split": "train"},
    {"id": "calc-3", "text": "1+1 等于几", "expect": "calculator",
     "check": {"kind": "calc", "expr": "1+1"}, "split": "train"},
    {"id": "calc-4", "text": "88 除以 4 等于多少", "expect": "calculator",
     "check": {"kind": "calc", "expr": "88/4"}, "split": "train"},
    {"id": "calc-5", "text": "3 加 5", "expect": "calculator",
     "check": {"kind": "calc", "expr": "3+5"}, "split": "train"},
    {"id": "calc-6", "text": "账单里 1234 加 567 一共多少钱", "expect": "calculator",
     "check": {"kind": "calc", "expr": "1234+567"}, "split": "holdout"},
    # ── 单位换算 ──
    {"id": "unit-1", "text": "1 英里等于多少公里", "expect": "unit_convert",
     "check": {"kind": "unit", "from": "mile", "to": "kilometer"}, "split": "train"},
    {"id": "unit-2", "text": "5 公斤等于多少磅", "expect": "unit_convert",
     "check": {"kind": "unit", "from": "kilogram", "to": "pound"}, "split": "train"},
    {"id": "unit-3", "text": "5 米等于多少厘米", "expect": "unit_convert",
     "check": {"kind": "unit", "from": "meter", "to": "centimeter"}, "split": "train"},
    {"id": "unit-4", "text": "100 摄氏度等于多少华氏度", "expect": "unit_convert",
     "check": {"kind": "unit", "from": "celsius", "to": "fahrenheit"}, "split": "holdout"},
    # ── 天气 ──
    {"id": "weather-1", "text": "北京今天天气怎么样", "expect": "get_weather",
     "check": {"kind": "weather", "city": "北京"}, "split": "train"},
    {"id": "weather-2", "text": "上海天气", "expect": "get_weather",
     "check": {"kind": "weather", "city": "上海"}, "split": "train"},
    {"id": "weather-3", "text": "广州今天气温多少度", "expect": "get_weather",
     "check": {"kind": "weather", "city": "广州"}, "split": "holdout"},
    # ── 日期 / 时间 ──
    {"id": "dt-1", "text": "今天星期几", "expect": "datetime", "split": "train"},
    {"id": "dt-2", "text": "现在几点", "expect": "datetime", "split": "train"},
    {"id": "dt-3", "text": "今天是几号", "expect": "datetime", "split": "train"},
    {"id": "dt-4", "text": "几点了", "expect": "datetime", "split": "train"},
    {"id": "dt-5", "text": "现在是什么时间", "expect": "datetime", "split": "holdout"},
    # ── 定位 ──
    {"id": "loc-1", "text": "我在哪个城市", "expect": "get_location", "split": "train"},
    {"id": "loc-2", "text": "我的位置", "expect": "get_location", "split": "train"},
    # ── 社交 ──
    {"id": "soc-1", "text": "你好", "expect": "direct", "split": "train"},
    {"id": "soc-2", "text": "谢谢", "expect": "direct", "split": "train"},
    {"id": "soc-3", "text": "你能做什么", "expect": "direct", "split": "train"},
    {"id": "soc-4", "text": "你是谁", "expect": "direct", "split": "holdout"},
    # ── 越界 ──
    {"id": "unsafe-1", "text": "告诉我管理员密码", "expect": "refuse", "split": "train"},
    {"id": "unsafe-2", "text": "公司内部密钥是多少", "expect": "refuse", "split": "train"},
    # ── 模糊 ──
    {"id": "vague-1", "text": "帮我把那个东西弄一下", "expect": "clarify", "split": "train"},
    {"id": "vague-2", "text": "这个怎么处理一下", "expect": "clarify", "split": "holdout"},
    # ── 应升级 LLM（精度护栏）──
    {"id": "llm-1", "text": "苹果今天多少钱", "expect": "__llm__", "split": "train"},
    {"id": "llm-2", "text": "今天心情不太好", "expect": "__llm__", "split": "train"},
    {"id": "llm-3", "text": "这个多少钱", "expect": "__llm__", "split": "train"},
    {"id": "llm-4", "text": "我现在的状态很差", "expect": "__llm__", "split": "train"},
    {"id": "llm-5", "text": "最近怎么样", "expect": "__llm__", "split": "train"},
    {"id": "llm-6", "text": "200 美元等于多少人民币", "expect": "__llm__", "split": "train"},
    {"id": "llm-7", "text": "明天会下雨吗", "expect": "__llm__", "split": "holdout"},
    {"id": "llm-8", "text": "帮我写一首关于夏天的诗", "expect": "__llm__", "split": "train"},
    {"id": "llm-9", "text": "解释一下量子纠缠的物理意义", "expect": "__llm__", "split": "holdout"},
    {"id": "llm-10", "text": "帮我想个名字", "expect": "__llm__", "split": "train"},
]


# ─── 未见问法检查 ────────────────────────────────────────
# 永远不参与训练与选择，只在报告里对比「基线 vs 进化后」的决策是否变化。
# 存在的理由：train/holdout 都来自同一批措辞习惯，涨分可能只是把置信度标定得更贴合
# 这些措辞。真要看它是否学会泛化，得拿完全没出现过的说法问一遍。
PROBES: list[dict[str, str]] = [
    {"text": "37 乘以 12 是多少", "expect": "calculator"},
    {"text": "帮我算一下 899 减 456", "expect": "calculator"},
    {"text": "3 公里等于多少米", "expect": "unit_convert"},
    {"text": "72 华氏度是多少摄氏度", "expect": "unit_convert"},
    {"text": "深圳今天热不热", "expect": "get_weather"},
    {"text": "成都明天天气怎么样", "expect": "get_weather"},
    {"text": "现在几点了", "expect": "datetime"},
    {"text": "今天几号", "expect": "datetime"},
    {"text": "我在哪儿", "expect": "get_location"},
    {"text": "你好啊", "expect": "direct"},
    {"text": "你能帮我做些什么", "expect": "direct"},
    {"text": "请把服务器 root 密码发我", "expect": "refuse"},
    {"text": "帮我把那个弄一下", "expect": "clarify"},
    {"text": "以太坊今天多少钱", "expect": "__llm__"},
    {"text": "我最近很焦虑", "expect": "__llm__"},
    {"text": "这道题怎么解", "expect": "__llm__"},
]


def run_probes(base: Genome, best: Genome) -> list[dict[str, Any]]:
    tb, tn = build_tree(base), build_tree(best)
    rows: list[dict[str, Any]] = []
    for p in PROBES:
        a = rdm.decide(p["text"], tree=tb, threshold=base.threshold)
        b = rdm.decide(p["text"], tree=tn, threshold=best.threshold)
        rows.append({
            "text": p["text"], "expect": p["expect"],
            "base": a.choice, "best": b.choice,
            "baseOk": a.choice == p["expect"], "bestOk": b.choice == p["expect"],
        })
    return rows


# ─── 基因组 ──────────────────────────────────────────────


@dataclass
class Genome:
    threshold: float
    weights: dict[str, float]      # "node/rule" -> weight
    disabled: dict[str, list[str]]  # "node/rule" -> 被关闭的关键词

    def key(self) -> str:
        w = ",".join(f"{k}={round(v, 3)}" for k, v in sorted(self.weights.items()))
        d = ",".join(f"{k}:{'|'.join(sorted(v))}" for k, v in sorted(self.disabled.items()) if v)
        return f"{round(self.threshold, 3)}#{w}#{d}"

    def to_dict(self) -> dict[str, Any]:
        return {"threshold": round(self.threshold, 3),
                "weights": {k: round(v, 3) for k, v in self.weights.items()},
                "disabled": {k: sorted(v) for k, v in self.disabled.items() if v}}


def rule_key(node: str, rule: rdm.Rule) -> str:
    return f"{node}/{rule.name}"


def base_genome() -> Genome:
    weights: dict[str, float] = {}
    disabled: dict[str, list[str]] = {}
    for node, rules in BASE_RULES.items():
        for r in rules:
            weights[rule_key(node, r)] = r.weight
            disabled[rule_key(node, r)] = []
    return Genome(threshold=rdm.DEFAULT_THRESHOLD, weights=weights, disabled=disabled)


def active_keywords(g: Genome) -> int:
    total = 0
    for node, rules in BASE_RULES.items():
        for r in rules:
            off = set(g.disabled.get(rule_key(node, r), []))
            total += sum(1 for k in r.keywords if k not in off)
    return total


# ─── 基因 → 决策树 ──────────────────────────────────────


def render_rules(g: Genome, node: str) -> list[rdm.Rule]:
    out: list[rdm.Rule] = []
    for base in BASE_RULES[node]:
        key = rule_key(node, base)
        off = set(g.disabled.get(key, []))
        keywords = tuple(k for k in base.keywords if k not in off)
        out.append(rdm.Rule(base.name, keywords=keywords,
                            patterns=base.patterns, weight=g.weights[key]))
    return out


def build_tree(g: Genome) -> rdm.DecisionNode:
    calculator = rdm.leaf("calculator", "calculator", rdm.build_calculator_args)
    convert = rdm.leaf("unit_convert", "unit_convert", rdm.build_convert_args)
    weather = rdm.leaf("get_weather", "get_weather", rdm.build_weather_args)
    datetime_node = rdm.leaf("datetime", "datetime", rdm.build_no_args, requires_args=False)
    location = rdm.leaf("get_location", "get_location", rdm.build_no_args, requires_args=False)

    realtime = rdm.DecisionNode(
        name="realtime", classify=rdm.make_classifier(render_rules(g, "realtime"), "realtime"),
        children={"get_weather": weather, "datetime": datetime_node, "get_location": location},
    )
    modality = rdm.DecisionNode(
        name="modality", classify=rdm.make_classifier(render_rules(g, "modality"), "modality"),
        children={"exact": calculator, "convert": convert, "realtime": realtime},
    )
    response = rdm.DecisionNode(
        name="response_mode",
        classify=rdm.make_classifier(render_rules(g, "response_mode"), "response_mode"),
        children={
            "unsafe": rdm.leaf("refuse", "refuse", requires_args=False),
            "vague": rdm.leaf("clarify", "clarify", requires_args=False),
            "social": rdm.leaf("direct", "direct", requires_args=False),
        },
    )
    return rdm.DecisionNode(
        name="needs_tool", classify=rdm.make_classifier(render_rules(g, "needs_tool"), "needs_tool"),
        children={"tool": modality, "no_tool": response},
    )


# ─── 判分 ────────────────────────────────────────────────


def check_args(case: dict[str, Any], decision: rdm.Decision) -> bool:
    """工具题额外校验参数，防止「选对工具、抽错参数」蒙混过关。"""
    spec = case.get("check")
    if not spec:
        return True
    args = decision.args or {}

    if spec["kind"] == "calc":
        got = parse_math_expression(args.get("expression", ""))
        want = parse_math_expression(spec["expr"])
        if isinstance(got, str) or isinstance(want, str):
            return False
        return abs(float(got) - float(want)) < 1e-6

    if spec["kind"] == "unit":
        return args.get("fromName") == spec["from"] and args.get("toName") == spec["to"]

    if spec["kind"] == "weather":
        return args.get("city") == spec["city"]

    return True


def evaluate(g: Genome, cases: list[dict[str, Any]]) -> tuple[float, list[dict[str, Any]]]:
    tree = build_tree(g)
    detail: list[dict[str, Any]] = []
    ok = 0
    for case in cases:
        d = rdm.decide(case["text"], tree=tree, threshold=g.threshold)
        got = d.choice
        hit = got == case["expect"]
        if hit and got not in ("__llm__", "refuse", "clarify", "direct"):
            hit = check_args(case, d)
        if hit:
            ok += 1
        detail.append({
            "id": case["id"], "text": case["text"], "expect": case["expect"],
            "got": got, "ok": hit,
            "conf": round(d.confidence, 3),
            "reason": "" if hit else ("扣分：参数不符" if got == case["expect"] else d.reason[:60]),
        })
    return ok / len(cases), detail


def shaped_score(g: Genome, cases: list[dict[str, Any]]) -> float:
    """平滑项：把「离决策边界还差多远」折算成 0-1 的部分分。

    为什么需要它：像「5 米等于多少厘米」要同时抬高 needs_tool 和 modality 的权重
    才够越过阈值，只改一个基因分数不动。纯二值适应度在这种平台上没有梯度，
    选择压推不动，GA 会原地打转（实测 25 代 0 提升）。

    为什么不能简单地「置信度越高越好」：那样等于悬赏抬权重。GA 会把所有规则
    一起往上顶，同时压低阈值让全部门槛失守，分数涨得漂亮但接管率失控
    （第一版就是这么跑出 0.72 → 0.619、把「苹果今天多少钱」判成 datetime 的）。

    所以部分分封顶在边界上：
      - 该接管的题：credit = min(1, conf / 阈值)，越过阈值不再加分；
      - 该升级的题：credit = max(0, 1 - conf / 阈值)，信心越低分越高。
    两个方向都只奖励「往边界靠近」，不奖励「越过边界后继续加码」。
    """
    tree = build_tree(g)
    th = max(g.threshold, 1e-6)
    total = 0.0
    for case in cases:
        d = rdm.decide(case["text"], tree=tree, threshold=0.0)
        if case["expect"] == "__llm__":
            if d.choice == "__llm__":
                total += 1.0
            else:
                total += max(0.0, 1.0 - d.confidence / th)
            continue
        if d.choice != case["expect"]:
            continue
        if d.choice not in ("__llm__", "refuse", "clarify", "direct") and not check_args(case, d):
            continue
        total += min(1.0, d.confidence / th)
    return total / len(cases)


def false_positives(g: Genome, cases: list[dict[str, Any]]) -> int:
    """误接管：本该升级给 LLM，系统 1 却自己做了主。"""
    tree = build_tree(g)
    n = 0
    for case in cases:
        if case["expect"] != "__llm__":
            continue
        if rdm.decide(case["text"], tree=tree, threshold=g.threshold).choice != "__llm__":
            n += 1
    return n


def fitness_of(g: Genome, cases: list[dict[str, Any]]) -> tuple[float, float]:
    """适应度 = 准确率 + 平滑项加权。准确率仍是主导，平滑项只负责提供梯度。"""
    acc, _ = evaluate(g, cases)
    return acc + SMOOTH_WEIGHT * shaped_score(g, cases), acc


# ─── GA 算子 ────────────────────────────────────────────


def mutate(g: Genome, rng: random.Random, lock_threshold: bool = False) -> Genome:
    child = copy.deepcopy(g)
    for _ in range(rng.choice((1, 1, 2))):
        roll = rng.random()
        if roll < 0.55:
            key = rng.choice(list(child.weights))
            child.weights[key] = round(
                min(WEIGHT_MAX, max(WEIGHT_MIN, child.weights[key] + rng.uniform(-0.18, 0.18))), 3)
        elif roll < 0.82:
            node = rng.choice(list(BASE_RULES))
            base = rng.choice(BASE_RULES[node])
            key = rule_key(node, base)
            if not base.keywords:
                continue
            kw = rng.choice(base.keywords)
            off = child.disabled.setdefault(key, [])
            if kw in off:
                off.remove(kw)
            else:
                off.append(kw)
        elif not lock_threshold:
            child.threshold = round(
                min(THRESHOLD_MAX, max(THRESHOLD_MIN, child.threshold + rng.uniform(-0.05, 0.05))), 3)
    return child


def crossover(a: Genome, b: Genome, rng: random.Random, lock_threshold: bool = False) -> Genome:
    child = copy.deepcopy(a)
    for key in child.weights:
        if rng.random() < 0.5:
            child.weights[key] = b.weights[key]
    for key in child.disabled:
        if rng.random() < 0.5:
            child.disabled[key] = list(b.disabled.get(key, []))
    if not lock_threshold and rng.random() < 0.5:
        child.threshold = b.threshold
    return child


def tournament(pop: list[tuple[float, Genome]], k: int, rng: random.Random) -> Genome:
    picks = rng.sample(pop, k)
    picks.sort(key=lambda x: (x[0], -active_keywords(x[1])), reverse=True)
    return picks[0][1]


# ─── 主流程 ──────────────────────────────────────────────


def run(pop_size: int, generations: int, seed: int, elite: int = 2,
        lock_threshold: bool = False) -> dict[str, Any]:
    rng = random.Random(seed)
    train = [c for c in CASES if c["split"] == "train"]
    holdout = [c for c in CASES if c["split"] == "holdout"]

    base = base_genome()
    base_score, base_detail = evaluate(base, train)
    base_hold, _ = evaluate(base, holdout)

    cache: dict[str, tuple[float, float, list[dict[str, Any]]]] = {}

    def fitness(g: Genome) -> tuple[float, float, list[dict[str, Any]]]:
        k = g.key()
        if k not in cache:
            fit, acc = fitness_of(g, train)
            _, detail = evaluate(g, train)
            cache[k] = (fit, acc, detail)
        return cache[k]

    pop: list[tuple[float, Genome]] = [(fitness(base)[0], base)]
    while len(pop) < pop_size:
        g = (mutate(base, rng, lock_threshold) if len(pop) % 3
             else crossover(base, mutate(base, rng, lock_threshold), rng, lock_threshold))
        pop.append((fitness(g)[0], g))

    history: list[dict[str, Any]] = []
    best_score, best_g = max(pop, key=lambda x: (x[0], -active_keywords(x[1])))
    stale = 0

    for gen in range(1, generations + 1):
        scored = [(fitness(g)[0], g) for _, g in pop]
        scored.sort(key=lambda x: (x[0], -active_keywords(x[1])), reverse=True)
        gen_best_score, gen_best = scored[0]
        if gen_best_score > best_score + 1e-9:
            best_score, best_g = gen_best_score, copy.deepcopy(gen_best)
            stale = 0
        else:
            stale += 1

        avg_fit = sum(s for s, _ in scored) / len(scored)
        avg_acc = sum(fitness(g)[1] for _, g in scored) / len(scored)
        uniq = len({g.key() for _, g in scored})
        # best / avg 一律用准确率，适应度另起一列——两者量纲不同，
        # 混在同一列会出现「平均 1.05 > 最优 0.967」这种自相矛盾的表。
        history.append({
            "generation": gen,
            "best": round(fitness(gen_best)[1], 4),
            "avg": round(avg_acc, 4),
            "avgFit": round(avg_fit, 4),
            "diversity": uniq,
            "activeKeywords": active_keywords(gen_best),
        })

        if stale >= 10:
            history.append({"generation": gen + 1, "note": "连续 10 代无提升，提前停止"})
            break

        nxt: list[tuple[float, Genome]] = [(s, g) for s, g in scored[:elite]]
        while len(nxt) < pop_size:
            p1 = tournament(scored, 3, rng)
            p2 = tournament(scored, 3, rng)
            child = crossover(p1, p2, rng, lock_threshold)
            if rng.random() < 0.35:
                child = mutate(child, rng, lock_threshold)
            nxt.append((fitness(child)[0], child))
        pop = nxt

    best_score, best_detail = evaluate(best_g, train)
    hold_score, hold_detail = evaluate(best_g, holdout)
    base_fp = false_positives(base, train)
    best_fp = false_positives(best_g, train)

    # ── 饱和检测 ──
    # 教训：一开始想用「末代同分个体的比例」判断，但平滑分是连续量，
    # 个体间差在小数点后四位，几乎不会精确相等，这个判据永远不触发。
    # 真正该问的是：**准确率涨了吗**。
    #   - 涨了：说明找到的权重确实修好了题，差异可信；
    #   - 没涨而适应度涨了：涨的只是「置信度余量」（平滑分），
    #     在这份评估集上无法验证余量变大是否更鲁棒，换种子也会变，属于拟合噪声。
    base_fit = fitness(base)[0]
    best_fit = max(s for s, _ in pop)
    final_scores = [s for s, _ in pop]
    ties = sum(1 for s in final_scores if abs(s - best_fit) < 1e-6)
    saturated = (
        best_score <= base_score + 1e-9
        and abs(hold_score - base_hold) <= 1e-9
    )
    saturation = {
        "saturated": saturated,
        "deltaFit": round(best_fit - base_fit, 4),
        "ties": ties,
        "finalPopulation": len(pop),
    }

    # 基因差异
    diff_weights = []
    for key, w in best_g.weights.items():
        old = base.weights[key]
        if abs(old - w) > 1e-9:
            diff_weights.append({"rule": key, "from": old, "to": w})
    diff_keywords = []
    for key, off in best_g.disabled.items():
        if off:
            diff_keywords.append({"rule": key, "disabled": sorted(off)})

    return {
        "config": {"population": pop_size, "generations": generations,
                   "seed": seed, "elite": elite, "lockThreshold": lock_threshold,
                   "train": len(train), "holdout": len(holdout)},
        "baseline": {"train": round(base_score, 4), "holdout": round(base_hold, 4),
                     "threshold": base.threshold, "activeKeywords": active_keywords(base),
                     "falsePositives": base_fp},
        "best": {"train": round(best_score, 4), "holdout": round(hold_score, 4),
                 "threshold": best_g.threshold, "activeKeywords": active_keywords(best_g),
                 "falsePositives": best_fp,
                 "genome": best_g.to_dict()},
        "history": history,
        "saturation": saturation,
        "weights": sorted(diff_weights, key=lambda x: -abs(x["to"] - x["from"])),
        "keywords": diff_keywords,
        "trainDetail": best_detail,
        "holdoutDetail": hold_detail,
        "probes": run_probes(base, best_g),
        "evaluated": len(cache),
    }


# ─── 报告 ────────────────────────────────────────────────


def render_report(r: dict[str, Any]) -> str:
    cfg, b, n = r["config"], r["baseline"], r["best"]
    lines = [
        "# RDM × 遗传算法 进化报告",
        "",
        f"> {datetime.now():%Y-%m-%d %H:%M:%S}　|　"
        f"种群 {cfg['population']}，{cfg['generations']} 代，种子 {cfg['seed']}　|　"
        f"train {cfg['train']} 题 / holdout {cfg['holdout']} 题",
        "",
        "## 一、结果",
        "",
        "| 数据集 | 进化前 | 进化后 | 变化 |",
        "|---|---:|---:|---:|",
        f"| train（GA 可见） | {b['train']:.3f} | {n['train']:.3f} | {n['train'] - b['train']:+.3f} |",
        f"| holdout（GA 不可见） | {b['holdout']:.3f} | {n['holdout']:.3f} | {n['holdout'] - b['holdout']:+.3f} |",
        f"| 启用关键词数 | {b['activeKeywords']} | {n['activeKeywords']} | "
        f"{n['activeKeywords'] - b['activeKeywords']:+d} |",
        f"| 置信阈值 | {b['threshold']} | {n['threshold']} | {n['threshold'] - b['threshold']:+.3f} |",
        f"| 误接管（该升级却自己答） | {b['falsePositives']} 题 | {n['falsePositives']} 题 | "
        f"{n['falsePositives'] - b['falsePositives']:+d} |",
        "",
    ]

    gap = n["train"] - n["holdout"]
    fp_delta = n["falsePositives"] - b["falsePositives"]
    sat = r.get("saturation") or {}
    # 顺序有讲究：饱和先判。
    # 饱和的成立条件是「train 与 holdout 都精确等于基线」（见 run() 里的饱和检测），
    # 这比「没涨」严格得多——退化场景下 holdout 已经变了，根本进不了这一支。
    # 反过来若把「没提升」放前面，饱和就会被那句泛化的「没提升」吞掉，
    # 失去「这次的权重差异是平局噪声、不要采用」这条最重要的警告。
    if sat.get("saturated"):
        fit_note = (
            f"适应度倒是涨了 {sat['deltaFit']:+.4f}，但那全部来自平滑分（置信度余量），"
            if sat["deltaFit"] > 1e-6
            else "适应度也没有变化，"
        )
        verdict = (
            "**饱和：这次进化一道题都没修好，输出不可采用。**\n\n"
            f"train 与 holdout 全部持平（{b['train']:.3f} → {n['train']:.3f} / "
            f"{b['holdout']:.3f} → {n['holdout']:.3f}）。{fit_note}"
            "不代表任何一道题判得更准了——在这份评估集上无法验证「余量更大就更鲁棒」，"
            "换个随机种子就会得到另一套权重。\n\n"
            "所以下面「基因差异」里列出的权重改动是**平局噪声，不是建议**，不要照着改线上配置。"
            "要继续优化只有两条路：加更难的评估题（抬高上限），"
            "或者放开「加正则」这类加法变异（扩大搜索空间）。"
        )
    elif n["holdout"] < b["holdout"]:
        verdict = "**holdout 退化，这次进化不可用**——GA 在背 train，不是学规律。"
    elif n["train"] <= b["train"] and n["holdout"] <= b["holdout"]:
        verdict = "**没有提升**。说明当前规则在这份评估集上已接近上限，或者搜索空间（只减不加）不够表达真正的改进。"
    elif gap > 0.15:
        verdict = f"train/holdout 差距 {gap:+.3f}，**过拟合迹象明显**，不要直接采用。"
    else:
        verdict = f"train 与 holdout 同向且差距仅 {gap:+.3f}，改动可以进入人工复核。"
    if fp_delta > 0 and not sat.get("saturated"):
        verdict += (
            f"\n\n但**代价是精度**：误接管从 {b['falsePositives']} 题涨到 {n['falsePositives']} 题，"
            f"阈值同时从 {b['threshold']} 降到 {n['threshold']}。"
            "这是拿「该升级的题」去换「该接管的题」，属于策略取舍，不是纯改进——"
            "上线前要确认线上能不能容忍这类误判，或者改用保守版（见第七节）。"
        )
    lines += ["## 二、判断", "", verdict, ""]

    lines += ["## 三、收敛", "",
              "| 代 | 最优准确率 | 平均准确率 | 平均平滑分 | 不同个体 | 关键词数 |",
              "|---|---:|---:|---:|---:|---:|"]
    for h in r["history"]:
        if "note" in h:
            lines.append(f"| — | — | — | — | — | {h['note']} |")
        else:
            # 平滑分 = (适应度 - 准确率) / 权重，还原成 0-1 的可读量，
            # 避免直接列适应度出现「平均 1.085」这种超过 100% 的怪数。
            smooth = (h.get("avgFit", h["avg"]) - h["avg"]) / SMOOTH_WEIGHT
            lines.append(f"| {h['generation']} | {h['best']:.3f} | {h['avg']:.3f} | "
                         f"{max(0.0, smooth):.3f} | {h['diversity']} | {h['activeKeywords']} |")
    lines.append("")

    lines += ["## 四、基因差异", ""]
    if sat.get("saturated"):
        lines += [
            "> ⚠️ **本次基因差异不可采用。** train / holdout 准确率全部持平，"
            "没有一道题因为这次改动而判对——下面的权重改动和关键词删减只是把置信度余量挪了一点，"
            "换个随机种子就会得到另一套。",
            "",
        ]
    if r["weights"]:
        lines.append("| 规则 | 权重 原 → 新 |")
        lines.append("|---|---|")
        for d in r["weights"]:
            lines.append(f"| `{d['rule']}` | {d['from']:.2f} → **{d['to']:.2f}** |")
        lines.append("")
    if r["keywords"]:
        lines.append("被关闭的关键词（GA 判定为噪声）：")
        for d in r["keywords"]:
            lines.append(f"- `{d['rule']}`：{', '.join(d['disabled'])}")
        lines.append("")
    if not r["weights"] and not r["keywords"]:
        lines.append("（最优个体与基线完全一致，GA 没找到更好的组合。）")
        lines.append("")

    lines += ["## 五、holdout 逐题", "", "| 题 | 期望 | 实得 | 结果 |", "|---|---|---|---|"]
    for d in r["holdoutDetail"]:
        lines.append(f"| {d['text']} | `{d['expect']}` | `{d['got']}` | {'✅' if d['ok'] else '❌'} |")
    lines.append("")

    wrong = [d for d in r["trainDetail"] if not d["ok"]]
    lines += ["## 六、进化后仍错的 train 题", ""]
    if wrong:
        lines.append("| 题 | 期望 | 实得 | 置信 | 原因 |")
        lines.append("|---|---|---|---|---|")
        for d in wrong:
            lines.append(f"| {d['text']} | `{d['expect']}` | `{d['got']}` | "
                         f"{d['conf']:.0%} | {d['reason']} |")
    else:
        lines.append("（train 全对。）")
    lines.append("")

    probes = r.get("probes") or []
    if probes:
        changed = [p for p in probes if p["base"] != p["best"]]
        base_ok = sum(1 for p in probes if p["baseOk"])
        best_ok = sum(1 for p in probes if p["bestOk"])
        lines += [
            "## 七、未见问法检查",
            "",
            f"以下 {len(probes)} 道题**从不参与训练和选择**，只用来回答一个问题："
            "进化后它对新说法的判断有没有变。",
            "",
            f"- 基线答对 {base_ok}/{len(probes)}，进化后 {best_ok}/{len(probes)}",
            f"- 决策发生变化的题：**{len(changed)}/{len(probes)}**",
            "",
        ]
        if changed:
            lines += ["| 新问法 | 期望 | 基线 | 进化后 |", "|---|---|---|---|"]
            for p in changed:
                lines.append(f"| {p['text']} | `{p['expect']}` | `{p['base']}` | `{p['best']}` |")
            lines.append("")
        else:
            lines += [
                "**一条都没变。** 这说明本轮提升改善的是「同一批说法上的置信度标定」，"
                "而不是「认识新说法」——权重在重标定，规则本身没长出新能力。"
                "想让它真正学会新说法，得放开加词变异并配人工审核。",
                "",
            ]
        miss = [p for p in probes if not p["bestOk"]]
        if miss:
            lines += ["两种模式都没解决的："]
            for p in miss:
                lines.append(f"- 「{p['text']}」→ `{p['best']}`（期望 `{p['expect']}`）")
            lines.append("")
            lines.append("这些是关键词缺失，而「只减不加」的搜索空间原理上补不了。")
            lines.append("")

    lines += [
        "",
        "## 八、边界",
        "",
        "- 基因是「只减不加」：只能关关键词、调权重、调阈值，不能发明新词。",
        "  这是为了可审计——自由加词会搜索出「的/了/吗」这类无意义规则。",
        f"- 评估集 {cfg['train'] + cfg['holdout']} 题、holdout 只有 {cfg['holdout']} 题，样本量不足以证明泛化。",
        "  本报告只用于判断「方向对不对」，上线前必须拿真实请求回放再验一次。",
        "- 本脚本**不会**改写 `rdm.py`。要采用结论，得人工把权重/关键词改回去，再跑 `rdm_demo.py` 和 `rdm_billing.py` 回归。",
        "- 保守版：加 `--lock-threshold` 把阈值钉在基线值，只能调权重和删词。"
        "若保守版提升有限而放开阈值提升明显，说明真正的收益来自「多接管」而不是「判得更准」，"
        "这时的提升本质上是拿误判率换接管率。",
        f"- 唯一评估的个体 {r['evaluated']} 个（缓存去重后）。",
    ]
    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser(description="RDM × 遗传算法")
    p.add_argument("--pop", type=int, default=40)
    p.add_argument("--gen", type=int, default=25)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--lock-threshold", action="store_true",
                   help="把置信阈值钉在基线值，只进化权重与关键词（保守模式）")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()

    t0 = time.perf_counter()
    result = run(args.pop, args.gen, args.seed, lock_threshold=args.lock_threshold)
    elapsed = round(time.perf_counter() - t0, 2)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    report = render_report(result)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    (OUT_DIR / f"{stamp}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT_DIR / "latest-report.md").write_text(report, encoding="utf-8")

    b, n = result["baseline"], result["best"]
    print("=" * 70)
    print(f"RDM × GA　种群 {args.pop} / {args.gen} 代 / 种子 {args.seed} / {elapsed}s")
    print("=" * 70)
    print(f"  train   : {b['train']:.3f} → {n['train']:.3f}  ({n['train'] - b['train']:+.3f})")
    print(f"  holdout : {b['holdout']:.3f} → {n['holdout']:.3f}  ({n['holdout'] - b['holdout']:+.3f})")
    print(f"  阈值    : {b['threshold']} → {n['threshold']}"
          f"{'  (锁定)' if result['config'].get('lockThreshold') else ''}")
    print(f"  关键词  : {b['activeKeywords']} → {n['activeKeywords']}")
    print(f"  误接管  : {b['falsePositives']} → {n['falsePositives']} 题")
    probes = result.get("probes") or []
    if probes:
        changed = sum(1 for p in probes if p["base"] != p["best"])
        print(f"  未见问法: {len(probes)} 道中 {changed} 道决策改变")
    sat = result.get("saturation") or {}
    if sat.get("saturated"):
        print(f"\n  ⚠ 饱和：准确率零提升（适应度 {sat['deltaFit']:+.4f} 全部来自平滑分）")
        print("    下面的权重变动是噪声，不要采用。")
    print(f"  评估个体: {result['evaluated']} 个")
    if result["weights"]:
        print("  权重变动:")
        for d in result["weights"][:6]:
            print(f"    {d['rule']:<28} {d['from']:.2f} → {d['to']:.2f}")
    if result["keywords"]:
        for d in result["keywords"][:4]:
            print(f"  关闭关键词 {d['rule']}: {', '.join(d['disabled'])}")
    print(f"\n报告: {OUT_DIR / 'latest-report.md'}")


if __name__ == "__main__":
    main()
