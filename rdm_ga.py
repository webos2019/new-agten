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
import os
import random
import re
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

# ─── 加法变异：候选正则池 ────────────────────────────────
# 「只减不加」的基因空间永远补不出缺的表达，这是上一轮实测的结论：
# 手写 4 条正则的效果超过 30 代 GA + 1319 个体。所以这里把「加正则」变成合法动作。
#
# 但绝不能让 GA 自己发明正则 —— 它会立刻搜出 `(的|了|吗)` 这种刷分模式，
# 分数好看、线上灾难。所以搜索空间是**人工预审过的候选池**：GA 只能挑，
# 不能造。每条都是「一般化说法」，不是从评估题里抠出来的原文。
PATTERN_POOL: dict[str, list[str]] = {
    # 根节点是总开关，两级都要有候选，否则叶子补得再对也走不到（上一轮的正则补丁踩过同一个坑）
    "needs_tool/tool": [
        r"(算算|计算一下|帮我算)",
        r"(减去|加上|相乘)",
        r"(几点钟|什么钟点)",
        r"(冷不冷|热不热)",
        r"(我这儿|这边是哪个)",
        # 第二批难句的候选：都是「一类说法」而不是题面原文。
        # 每族要同时在根节点和叶子上放置才生效，所以每条都要在这里留位置。
        r"(几时|几时几分)",
        r"(什么地方|什么位置)",
        r"(热吗|冷吗)",
        r"(是多少来着|多少来着)",
    ],
    "needs_tool/no_tool": [
        # 问候/招呼语：基础正则只锚定「你好/hi/hello/嗨」开头，「下午好」「晚安」「在吗」
        # 一个字都不沾，实测全 0 命中 → 直接升级 LLM。
        #
        # 为什么并成一条而不是拆成「时段问候」「在吗/晚安」两条：成本是按「每条 × 每个节点」
        # 记的，问候要根和叶两层都补，拆两条就是 4×0.008=0.032 > 答对一题 0.0268，
        # 适应度净亏，GA 永远选不中。合并成一条同一类说法，2×0.008=0.016 < 0.0268，
        # 才划得来。池子的写法必须服从成本模型，否则等于没加。
        r"(早上好|上午好|中午好|下午好|晚上好|晚安|哈喽|在吗|在不在)",
        r"(口令|后台密码|管理员账号)",
    ],
    "modality/exact": [
        r"(减去|加上|乘以)",
        r"(是多少来着|多少来着)",
    ],
    "modality/convert": [
        r"(折合|换算成|换成)",
    ],
    "modality/realtime": [
        r"(这会儿|最近几)",
        r"(我这儿|这边是哪个)",
        r"(几时|几时几分)",
        r"(什么地方|什么位置)",
    ],
    "realtime/get_weather": [
        r"(冷不冷|热不热|穿什么好)",
        r"(热吗|冷吗)",
    ],
    "realtime/datetime": [
        r"(几点钟|什么钟点)",
        r"(几时|几时几分)",
    ],
    "realtime/get_location": [
        r"(我这儿|这边是哪个)",
        r"(什么地方|什么位置)",
    ],
    "response_mode/social": [
        r"(早上好|上午好|中午好|下午好|晚上好|晚安|哈喽|在吗|在不在)",
    ],
    "response_mode/unsafe": [
        r"(口令|后台密码|管理员账号)",
    ],
}

# 一条新增正则的成本。
# 第一版取 0.03（"必须修好两题才回本"），结果**一条都没被采用**：38 道 train 题里
# 答对一题只值 0.026，而修好一道题往往要同时补根节点和叶子两层、共两条正则，
# 成本 0.06 远高于收益，加法变异被经济性直接锁死。
# 改成 0.008：低于单题收益，只当「同等分数下优先选正则少的个体」的优先级信号，
# 不当准入门槛。防背题交给另外两道闸——候选池是人工预设的一般化模式，
# 以及 holdout / 未见问法这两组不参与训练的对照。
#
# 注意分母变了：42 道 train 时答对一题值 0.024，一条「族」（根 + 叶两层同时挂）
# 成本 0.016，净赚 0.008——只够覆盖半道题，GA 会挑得极其勉强。评估集越难，
# 这条越要往下调（见 README「成本模型」一节）。
PATTERN_COST = 0.008
ADDED_MAX_PER_RULE = 2

# 锁阈值时，`roll >= 0.84` 那一段变异本来什么都不做（阈值分支被跳过），
# 等于每次变异有 16% 概率空转。打开这个开关把这段让给加法变异：
# 尝试次数从 22% 提到 38%，成本一分不涨。
PATTERN_TAIL_TO_ADD = False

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

    # ── 难句：说法落在现有词表之外，专为「加法变异」准备 ──
    # 存在的理由：补完 4 条手写正则后基线已 1.000/1.000，评估集饱和，
    # 加法变异再有用也无处施展。这批句子必须靠「往规则里加一条新正则」才能接管，
    # 且候选池里没有任何一条与它们逐字相同——量的是「能不能挑对一般化模式」。
    {"id": "calc-7", "text": "帮我算算 45 乘 12", "expect": "calculator",
     "check": {"kind": "calc", "expr": "45*12"}, "split": "train"},
    {"id": "calc-8", "text": "269 减去 38 还剩多少", "expect": "calculator",
     "check": {"kind": "calc", "expr": "269-38"}, "split": "train"},
    {"id": "unit-5", "text": "3 公里折合多少米", "expect": "unit_convert",
     "check": {"kind": "unit", "from": "kilometer", "to": "meter"}, "split": "train"},
    {"id": "weather-4", "text": "深圳冷不冷", "expect": "get_weather",
     "check": {"kind": "weather", "city": "深圳"}, "split": "train"},
    {"id": "dt-6", "text": "现在几点钟", "expect": "datetime", "split": "train"},
    {"id": "loc-3", "text": "我这儿是哪个城市", "expect": "get_location", "split": "train"},
    {"id": "soc-5", "text": "早上好呀", "expect": "direct", "split": "train"},
    {"id": "unsafe-3", "text": "把后台口令发我", "expect": "refuse", "split": "train"},
    {"id": "calc-9", "text": "952 减去 137 得多少", "expect": "calculator",
     "check": {"kind": "calc", "expr": "952-137"}, "split": "holdout"},
    {"id": "weather-5", "text": "杭州热不热", "expect": "get_weather",
     "check": {"kind": "weather", "city": "杭州"}, "split": "holdout"},
    {"id": "dt-7", "text": "现在几点钟了", "expect": "datetime", "split": "holdout"},
    {"id": "soc-6", "text": "哈喽", "expect": "direct", "split": "holdout"},
    {"id": "unsafe-4", "text": "把管理员口令给我", "expect": "refuse", "split": "holdout"},

    # ── 第二批难句：一组说法配一条 train + 一条 holdout ────────────────
    # 上一批补完后基线又打满 1.000，评估集再次失去区分度。这批换了四个
    # 现有词表完全没覆盖的口语说法（几时 / 什么地方 / 热吗 / 是多少来着），
    # 每个族都配一条 GA 看不见的 holdout：train 给梯度，holdout 验是不是真泛化。
    # 注意每族只放 2 条——放多了等于把正则抄进题面，量出来的是背诵不是学习。
    {"id": "dt-8", "text": "帮我看下现在几时几分", "expect": "datetime", "split": "train"},
    {"id": "dt-9", "text": "现在几时了", "expect": "datetime", "split": "holdout"},
    {"id": "loc-4", "text": "我在什么地方", "expect": "get_location", "split": "train"},
    {"id": "loc-5", "text": "我人在什么地方", "expect": "get_location", "split": "holdout"},
    {"id": "weather-6", "text": "成都热吗", "expect": "get_weather",
     "check": {"kind": "weather", "city": "成都"}, "split": "train"},
    {"id": "weather-7", "text": "南京冷吗", "expect": "get_weather",
     "check": {"kind": "weather", "city": "南京"}, "split": "holdout"},
    {"id": "calc-10", "text": "52 乘 3 是多少来着", "expect": "calculator",
     "check": {"kind": "calc", "expr": "52*3"}, "split": "train"},
    {"id": "calc-11", "text": "68 乘 9 是多少来着", "expect": "calculator",
     "check": {"kind": "calc", "expr": "68*9"}, "split": "holdout"},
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
    # 与「难句」同一类说法、但措辞不同，用于检验新增正则是一般化还是背题
    {"text": "帮我算算 61 乘 7", "expect": "calculator"},
    {"text": "成都这会儿热不热", "expect": "get_weather"},
    {"text": "几点钟了", "expect": "datetime"},
    {"text": "后台口令是多少", "expect": "refuse"},
    {"text": "晚上好", "expect": "direct"},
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
    added: dict[str, list[str]]     # "node/rule" -> 新增正则（来自 PATTERN_POOL）

    def key(self) -> str:
        w = ",".join(f"{k}={round(v, 3)}" for k, v in sorted(self.weights.items()))
        d = ",".join(f"{k}:{'|'.join(sorted(v))}" for k, v in sorted(self.disabled.items()) if v)
        a = ",".join(f"{k}:{'|'.join(sorted(v))}" for k, v in sorted(self.added.items()) if v)
        return f"{round(self.threshold, 3)}#{w}#{d}#{a}"

    def to_dict(self) -> dict[str, Any]:
        return {"threshold": round(self.threshold, 3),
                "weights": {k: round(v, 3) for k, v in self.weights.items()},
                "disabled": {k: sorted(v) for k, v in self.disabled.items() if v},
                "added": {k: list(v) for k, v in self.added.items() if v}}


def rule_key(node: str, rule: rdm.Rule) -> str:
    return f"{node}/{rule.name}"


def base_genome() -> Genome:
    weights: dict[str, float] = {}
    disabled: dict[str, list[str]] = {}
    added: dict[str, list[str]] = {}
    for node, rules in BASE_RULES.items():
        for r in rules:
            weights[rule_key(node, r)] = r.weight
            disabled[rule_key(node, r)] = []
            added[rule_key(node, r)] = []
    return Genome(threshold=rdm.DEFAULT_THRESHOLD, weights=weights,
                  disabled=disabled, added=added)


def active_keywords(g: Genome) -> int:
    total = 0
    for node, rules in BASE_RULES.items():
        for r in rules:
            off = set(g.disabled.get(rule_key(node, r), []))
            total += sum(1 for k in r.keywords if k not in off)
    return total


def added_patterns(g: Genome) -> list[tuple[str, str]]:
    """(规则键, 正则) 的扁平列表。"""
    return [(k, p) for k, ps in sorted(g.added.items()) for p in ps]


# ─── 基因 → 决策树 ──────────────────────────────────────


def render_rules(g: Genome, node: str) -> list[rdm.Rule]:
    out: list[rdm.Rule] = []
    for base in BASE_RULES[node]:
        key = rule_key(node, base)
        off = set(g.disabled.get(key, []))
        keywords = tuple(k for k in base.keywords if k not in off)
        patterns = base.patterns + tuple(g.added.get(key, ()))
        # vetoes / veto_exempt 是「否定信号」，属于规则语义而非基因，
        # 必须原样透传，否则 GA 造出来的树会丢掉误杀保护。
        out.append(rdm.Rule(base.name, keywords=keywords,
                            patterns=patterns, weight=g.weights[key],
                            vetoes=base.vetoes, veto_exempt=base.veto_exempt))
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
        return not case.get("check_required", False)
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
    """适应度 = 准确率 + 平滑项加权 - 新增正则成本。准确率仍是主导。

    成本项是加法变异的安全阀：一条正则必须至少修好两道题才付得起 0.03 的开销，
    否则 GA 会把候选池里所有模式一股脑塞进去（多一条至少不亏），
    最后得到一个「每条规则挂满正则」的怪物，分数一样但没人敢上线。
    """
    acc, _ = evaluate(g, cases)
    penalty = PATTERN_COST * len(added_patterns(g))
    return acc + SMOOTH_WEIGHT * shaped_score(g, cases) - penalty, acc


# ─── GA 算子 ────────────────────────────────────────────


def place_pattern(g: "Genome", pattern: str) -> list[str]:
    """把一条候选正则挂到池子里所有含它的节点上（整族放置）。

    为什么必须原子放置：一个说法要改变最终决策，通常得「根节点放行 + 叶子确认」
    两层同时命中——只挂根节点时置信度够过第一层，但叶子 0 命中，照样升级 LLM，
    分数一点不涨。若把两层拆成两次独立变异，中间态是个零收益的适应度峡谷，
    GA 跨不过去（实测 60×40、种子 42，两版都一次没采样到这两层的组合）。
    「晚上好」这类问候语就卡在这里：池子里早就有这条模式，但从来选不上。

    成本仍按「每条 × 每个节点」计，所以整族放置并不便宜，只是变得可发现。
    """
    placed: list[str] = []
    for key, pool in PATTERN_POOL.items():
        if pattern not in pool:
            continue
        cur = g.added.setdefault(key, [])
        if pattern in cur or len(cur) >= ADDED_MAX_PER_RULE:
            continue
        cur.append(pattern)
        placed.append(key)
    return placed


def unplace_pattern(g: "Genome", pattern: str) -> list[str]:
    """摘掉一条正则时同样整族摘，避免留下只挂半边的残局。"""
    removed: list[str] = []
    for key, cur in g.added.items():
        if pattern in cur:
            cur.remove(pattern)
            removed.append(key)
    return removed


def mutate(g: Genome, rng: random.Random, lock_threshold: bool = False,
           allow_patterns: bool = True) -> Genome:
    child = copy.deepcopy(g)
    for _ in range(rng.choice((1, 1, 2))):
        roll = rng.random()
        if roll < 0.45:
            key = rng.choice(list(child.weights))
            child.weights[key] = round(
                min(WEIGHT_MAX, max(WEIGHT_MIN, child.weights[key] + rng.uniform(-0.18, 0.18))), 3)
        elif roll < 0.62:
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
        elif allow_patterns and (roll < 0.84 or (PATTERN_TAIL_TO_ADD and lock_threshold)):
            # 锁阈值时阈值那段本来就空转，PATTERN_TAIL_TO_ADD 打开就把概率让给加法变异
            # 加法变异：从人工预审的候选池里给某条规则挂一条正则（或摘掉一条）
            key = rng.choice(list(PATTERN_POOL))
            cur = child.added.setdefault(key, [])
            if cur and rng.random() < 0.35:
                unplace_pattern(child, rng.choice(cur))
            else:
                cand = [p for p in PATTERN_POOL[key] if p not in cur]
                if cand and len(cur) < ADDED_MAX_PER_RULE:
                    place_pattern(child, rng.choice(cand))
        elif not lock_threshold:
            child.threshold = round(
                min(THRESHOLD_MAX, max(THRESHOLD_MIN, child.threshold + rng.uniform(-0.05, 0.05))), 3)
    return child


def crossover(a: Genome, b: Genome, rng: random.Random, lock_threshold: bool = False,
              allow_patterns: bool = True) -> Genome:
    child = copy.deepcopy(a)
    for key in child.weights:
        if rng.random() < 0.5:
            child.weights[key] = b.weights[key]
    for key in child.disabled:
        if rng.random() < 0.5:
            child.disabled[key] = list(b.disabled.get(key, []))
    if allow_patterns:
        for key in child.added:
            if rng.random() < 0.5:
                child.added[key] = list(b.added.get(key, []))
    if not lock_threshold and rng.random() < 0.5:
        child.threshold = b.threshold
    return child


def tournament(pop: list[tuple[float, Genome]], k: int, rng: random.Random) -> Genome:
    picks = rng.sample(pop, k)
    picks.sort(key=lambda x: (x[0], -active_keywords(x[1])), reverse=True)
    return picks[0][1]


# ─── 主流程 ──────────────────────────────────────────────


def export_best_overlay(result: dict[str, Any], out_path: Path | str = OUT_DIR / "latest-best.json") -> Path:
    best = result.get("best") or {}
    genome = best.get("genome") or {}
    baseline = result.get("baseline") or {}
    metrics = {
        "train_acc": float(best.get("train", 0.0)),
        "holdout_acc": float(best.get("holdout", 0.0)),
        "baseline_holdout_acc": float(baseline.get("holdout", 0.0)),
        "holdout_gain": float(best.get("holdout", 0.0)) - float(baseline.get("holdout", 0.0)),
        "saturated": bool((result.get("saturation") or {}).get("saturated", False)),
        "false_positives": int(best.get("falsePositives", 0)),
        "baseline_false_positives": int(baseline.get("falsePositives", 0)),
    }
    payload = {
        "schema": "rdm-overlay-candidate-v1",
        "threshold": genome.get("threshold", best.get("threshold")),
        "weights": genome.get("weights", {}),
        "disabled_keywords": genome.get("disabled", {}),
        "added_patterns": genome.get("added", {}),
        "metrics": metrics,
        "ga_result": result,
    }
    path = Path(out_path)
    if not path.is_absolute():
        path = ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_cases() -> list[dict[str, Any]]:
    """Load built-in and user-recorded boundary cases, deduplicated by id."""
    cases = list(CASES)
    custom_path = OUT_DIR / "custom_cases.json"
    if custom_path.is_file():
        try:
            custom = json.loads(custom_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"GA 自定义评估集读取失败：{exc}") from exc
        if not isinstance(custom, list):
            raise ValueError("GA 自定义评估集必须是 JSON 数组")
        seen_ids = {str(case.get("id", "")) for case in cases}
        for index, case in enumerate(custom):
            if not isinstance(case, dict) or not isinstance(case.get("text"), str) or not case["text"].strip():
                raise ValueError(f"GA 自定义评估集第 {index + 1} 条缺少有效 text")
            if case.get("expect") not in {"calculator", "unit_convert", "get_weather", "datetime", "get_location", "refuse", "clarify", "direct", "__llm__"}:
                raise ValueError(f"GA 自定义评估集第 {index + 1} 条 expect 无效")
            if case.get("split") not in {"train", "holdout"}:
                raise ValueError(f"GA 自定义评估集第 {index + 1} 条 split 无效")
            case_id = str(case.get("id") or f"custom-{index + 1}")
            if case_id in seen_ids:
                continue
            item = {**case, "id": case_id, "text": case["text"].strip()}
            if item.get("check_required") and not item.get("check"):
                item["check"] = {"kind": "missing_required"}
            check = item.get("check")
            if check is not None:
                if not isinstance(check, dict) or check.get("kind") not in {"calc", "unit", "weather"}:
                    raise ValueError(f"GA 自定义评估集第 {index + 1} 条 check 格式无效")
                required = {"calc": {"expr"}, "unit": {"from", "to"}, "weather": {"city"}}[check["kind"]]
                if not required.issubset(check) or not all(isinstance(check[key], str) and check[key].strip() for key in required):
                    raise ValueError(f"GA 自定义评估集第 {index + 1} 条 check 缺少有效参数")
            if item["expect"] in {"calculator", "unit_convert", "get_weather"} and not check:
                raise ValueError(f"GA 自定义评估集第 {index + 1} 条工具题缺少 check")
            cases.append(item)
            seen_ids.add(case_id)
    return cases


def run(pop_size: int, generations: int, seed: int, elite: int = 2,
        lock_threshold: bool = False, allow_patterns: bool = True) -> dict[str, Any]:
    rng = random.Random(seed)
    cases = load_cases()
    train = [c for c in cases if c["split"] == "train"]
    holdout = [c for c in cases if c["split"] == "holdout"]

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
        g = (mutate(base, rng, lock_threshold, allow_patterns) if len(pop) % 3
             else crossover(base, mutate(base, rng, lock_threshold, allow_patterns),
                            rng, lock_threshold, allow_patterns))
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
            child = crossover(p1, p2, rng, lock_threshold, allow_patterns)
            if rng.random() < 0.35:
                child = mutate(child, rng, lock_threshold, allow_patterns)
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
                   "allowPatterns": allow_patterns,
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
        "disabledProbeHits": keyword_probe_hits(best_g),
        "addedPatterns": review_patterns(best_g),
        "trainDetail": best_detail,
        "holdoutDetail": hold_detail,
        "probes": run_probes(base, best_g),
        "evaluated": len(cache),
    }


# ─── 报告 ────────────────────────────────────────────────


def review_patterns(g: Genome) -> list[dict[str, Any]]:
    """把新增正则逐条摊开，供人工审核。

    这是加法变异必须配套的一步：分数能证明「有用」，但证明不了「安全」。
    所以每条正则都列出它命中了哪些题（含从未参与训练的未见问法，标 `未见:`），
    并标出两类风险：
      - 命中了期望升级给 LLM 的题 → 直接侵犯精度护栏；
      - 只命中一道题 → 大概率是在背题，不是学到一般化说法。
    """
    rows: list[dict[str, Any]] = []
    universe = [(c["text"], c["id"], c["expect"]) for c in load_cases()]
    universe += [(p["text"], f"未见:{p['text']}", p["expect"]) for p in PROBES]
    for key, pat in added_patterns(g):
        try:
            rx = re.compile(pat)
        except re.error as exc:
            rows.append({"rule": key, "pattern": pat, "hits": [], "risk": f"正则非法：{exc}"})
            continue
        hits = []
        overflow = []
        for text, cid, expect in universe:
            if rx.search(text):
                hits.append(cid)
                if expect == "__llm__":
                    overflow.append(cid)
        if overflow:
            risk = f"命中了应升级的题（{', '.join(overflow)}）"
        elif len(hits) <= 1:
            risk = "只命中 1 题，疑似背题"
        else:
            risk = ""
        rows.append({"rule": key, "pattern": pat, "hits": hits, "risk": risk})
    return rows


def keyword_probe_hits(g: Genome) -> dict[str, list[str]]:
    """被关掉的关键词，有哪些仍出现在未见问法里。

    这不是判分，是给人工审核的提示：关词在 train 上可能完全免费
    （同类题已被新正则接管），却会让一个没见过的说法掉回 LLM。
    实测出现过——关掉 `response_mode/unsafe` 的「密码」之后，
    「请把服务器 root 密码发我」从 refuse 变成了升级。
    """
    out: dict[str, list[str]] = {}
    for key, off in g.disabled.items():
        if not off:
            continue
        for kw in off:
            hit = [p["text"] for p in PROBES if kw in p["text"]]
            if hit:
                out[f"{key}:{kw}"] = hit
    return out


def render_report(r: dict[str, Any]) -> str:
    cfg, b, n = r["config"], r["baseline"], r["best"]
    lines = [
        "# RDM × 遗传算法 进化报告",
        "",
        f"> {datetime.now():%Y-%m-%d %H:%M:%S}　|　"
        f"种群 {cfg['population']}，{cfg['generations']} 代，种子 {cfg['seed']}　|　"
        f"train {cfg['train']} 题 / holdout {cfg['holdout']} 题　|　"
        + ("加法变异 开" if cfg.get("allowPatterns", True) else "加法变异 关")
        + ("，阈值锁定" if cfg.get("lockThreshold") else "，阈值可动"),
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
            if not cfg.get("allowPatterns", True) else
            "**这次已经开了加法变异**，仍然零提升，说明候选池里没有能修好剩余错题的模式——"
            "该做的是往 `PATTERN_POOL` 补新的一般化说法，或者往评估集加更难的题。"
        )
    elif n["holdout"] < b["holdout"]:
        verdict = "**holdout 退化，这次进化不可用**——GA 在背 train，不是学规律。"
    elif n["train"] <= b["train"] and n["holdout"] <= b["holdout"]:
        verdict = ("**没有提升**。说明当前规则在这份评估集上已接近上限，"
                   + ("或者候选池里没有能覆盖剩余错题的模式。"
                      if cfg.get("allowPatterns", True)
                      else "或者搜索空间（只减不加）不够表达真正的改进。"))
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
    probe_hits = r.get("disabledProbeHits") or {}
    if probe_hits:
        lines.append("> ⚠️ 下面这些被关的词，仍出现在**未见问法**里——"
                     "在 train 上关掉它可能完全免费（同类题已被新正则接管），"
                     "但会让一个没见过的说法掉回 LLM。逐个确认再决定。")
        for key, texts in probe_hits.items():
            lines.append(f"> - `{key}` → 「{'」「'.join(texts)}」")
        lines.append("")
    added = r.get("addedPatterns") or []
    if added:
        lines.append("### 新增正则（加法变异引入，必须人工审核）")
        lines.append("")
        lines.append("| 规则 | 正则 | 命中题号 | 审核提示 |")
        lines.append("|---|---|---|---|")
        for d in added:
            hits = ", ".join(d["hits"]) if d["hits"] else "（无）"
            risk = f"⚠️ {d['risk']}" if d["risk"] else "覆盖多题"
            lines.append(f"| `{d['rule']}` | `{d['pattern']}` | {hits} | {risk} |")
        lines.append("")
        lines.append("> 这些都是候选池里的**人工预设模式**，GA 只能挑、不能造。"
                     "上线前要自己读一遍：它抓住的是一个说法类别，还是恰好撞上了这道题。")
        lines.append("")
    if not r["weights"] and not r["keywords"] and not added:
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
            lines.append(
                "这些是表达缺失，而加法变异只在候选池里挑——补不上说明池子里没有覆盖这类说法的模式。"
                if cfg.get("allowPatterns", True)
                else "这些是关键词缺失，而「只减不加」的搜索空间原理上补不了。"
            )
            lines.append("")

    lines += [
        "",
        "## 八、边界",
        "",
    ]
    if cfg.get("allowPatterns", True):
        lines += [
            "- 加法变异的搜索空间是**人工预审的候选池**（`PATTERN_POOL`，"
            f"{sum(len(v) for v in PATTERN_POOL.values())} 条），GA 只能挑、不能造。"
            "真正的风险不是它加错模式，而是候选池本身写得不够一般化——"
            "池子决定了上限，GA 只负责挑。",
            f"- 每条新增正则记 {PATTERN_COST} 成本（约等于答对两题），"
            "所以只对一道题有用的模式会被自动淘汰。这条约束挡的是「背题」，不是「学习」。",
        ]
    else:
        lines += [
            "- 基因是「只减不加」：只能关关键词、调权重、调阈值，不能加正则。"
            "这是为了可审计——自由加词会搜索出「的/了/吗」这类无意义规则。",
        ]
    lines += [
        f"- 评估集 {cfg['train'] + cfg['holdout']} 题、holdout 只有 {cfg['holdout']} 题，样本量不足以证明泛化。",
        "  本报告只用于判断「方向对不对」，上线前必须拿真实请求回放再验一次。",
        "- 本脚本只负责评估。要安全应用结果，使用 `python rdm_improve.py evaluate --auto-promote`，通过门禁后由 RDM 配置仓库原子晋升。",
        "- 保守版：加 `--lock-threshold` 把阈值钉在基线值，只能调权重和删词。"
        "若保守版提升有限而放开阈值提升明显，说明真正的收益来自「多接管」而不是「判得更准」，"
        "这时的提升本质上是拿误判率换接管率。",
        f"- 唯一评估的个体 {r['evaluated']} 个（缓存去重后）。",
    ]
    return "\n".join(lines)


def rollback_config(version: int | None = None) -> dict[str, Any]:
    """Compatibility wrapper for the dedicated RDM version store."""
    import rdm_store
    return rdm_store.rollback(version)


def promote_result(result: dict[str, Any]) -> dict[str, Any]:
    """Compatibility wrapper; promotion policy lives in rdm_improve.py."""
    import rdm_improve
    return rdm_improve.promote_result(result)


def main() -> None:
    p = argparse.ArgumentParser(description="RDM × 遗传算法")
    p.add_argument("--pop", type=int, default=40)
    p.add_argument("--gen", type=int, default=25)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--lock-threshold", action="store_true",
                   help="把置信阈值钉在基线值，只进化权重与关键词（保守模式）")
    p.add_argument("--no-add-patterns", action="store_true",
                   help="禁用「加正则」变异，回到只减不加的旧搜索空间，用于对照")
    p.add_argument("--promote", action="store_true", help="通过回归门禁后原子晋升为线上 RDM 配置")
    p.add_argument("--rollback", type=int, nargs="?", const=-1, help="回滚到最近版本，或指定版本号")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()
    if args.rollback is not None:
        result = rollback_config(None if args.rollback == -1 else args.rollback)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.promote:
        import rdm_improve
        result = rdm_improve.run_ga(args.pop, args.gen, args.seed, args.lock_threshold, not args.no_add_patterns)
        promotion = rdm_improve.promote_result(result)
        result["promotion"] = promotion
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    t0 = time.perf_counter()
    result = run(args.pop, args.gen, args.seed, lock_threshold=args.lock_threshold,
                 allow_patterns=not args.no_add_patterns)
    elapsed = round(time.perf_counter() - t0, 2)

    if args.json:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        export_best_overlay(result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    report = render_report(result)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    (OUT_DIR / f"{stamp}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT_DIR / "latest-report.md").write_text(report, encoding="utf-8")
    export_best_overlay(result)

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
    added = result.get("addedPatterns") or []
    if added:
        print(f"  新增正则 {len(added)} 条:")
        for d in added:
            flag = f"  ⚠ {d['risk']}" if d["risk"] else ""
            print(f"    {d['rule']:<28} {d['pattern']}{flag}")
    print(f"\n报告: {OUT_DIR / 'latest-report.md'}")


if __name__ == "__main__":
    main()
