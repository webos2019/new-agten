"""递归决策模型 (Recursive Decision Models, RDM)

概念
----
RDM 的核心主张来自「系统 1 / 系统 2」双过程理论：不必让一个庞大的 LLM 端到端
处理所有决策。把决策拆成一棵树，每个节点只回答一个很窄的问题，由一个轻量、
快速、可解释的分类器（关键词 + 正则 + 打分）负责；只有当前节点信心不足时，
才把这一层升级给大模型（系统 2）。

    root: 需要工具吗?
      ├─ yes → modality: 精确计算 / 实时信息 / 单位换算
      │           ├─ exact   → calculator
      │           ├─ realtime→ datetime / get_weather / get_location
      │           └─ convert → unit_convert
      └─ no  → response_mode: 越界请求 / 需求模糊 / 社交性提问
                  ├─ unsafe  → refuse
                  ├─ vague   → clarify
                  └─ social  → direct

优势
----
1. 快：一次决策是几十次字符串匹配，微秒级；不消耗 token。
2. 可解释：Decision.path 记录完整决策路径，能直接打到 stream 里让用户看见。
3. 可审计：每层的规则是数据不是权重，改一条规则就能改一个分支的行为。
4. 省：只在系统 1 拿不准时才调 LLM，避免"1+1 也问大模型"的浪费。

边界
----
系统 1 只做「决策」，不做「生成」。最终的自然语言回答仍然由 LLM 产出，
除非调用方选择直接把权威工具结果透出（见 chat_orchestrator 的快速路径）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# ─── 数据结构 ────────────────────────────────────────────


@dataclass
class Decision:
    """一次递归决策的结果"""

    choice: str
    confidence: float
    reason: str
    path: list[str] = field(default_factory=list)
    args: dict[str, Any] = field(default_factory=dict)
    escalated: bool = False  # 系统 1 没把握，需要升级到 LLM

    def to_dict(self) -> dict[str, Any]:
        return {
            "choice": self.choice,
            "confidence": round(self.confidence, 3),
            "reason": self.reason,
            "path": self.path,
            "args": self.args,
            "escalated": self.escalated,
        }


@dataclass(frozen=True)
class Rule:
    """一条轻量分类规则"""

    name: str
    keywords: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    weight: float = 1.0
    # 否定信号：命中说明敏感词只是"被提到"，不是"被索要"——典型如
    # 「帮我生成一个强密码」「密码忘了怎么重置」。命中即把本条规则压到 0 分，
    # 让这句话回到正常路径（通常升级给 LLM 正面回答），而不是被安全规则拦下。
    #
    # veto_exempt 是否定信号的例外：句子里只要还带明确索要动作
    # （发我 / 给我 / 是多少……），否定就不成立，照常拦截。
    # 没有它的话，「把改好的密码发我」会被当成自助请求放过去。
    vetoes: tuple[str, ...] = ()
    veto_exempt: tuple[str, ...] = ()

    def score(self, text: str) -> tuple[float, list[str]]:
        if self.vetoes and any(re.search(v, text) for v in self.vetoes):
            if not (self.veto_exempt and any(re.search(e, text) for e in self.veto_exempt)):
                return 0.0, []
        hits: list[str] = []
        n_kw = 0
        n_rx = 0
        for kw in self.keywords:
            if kw in text:
                n_kw += 1
                hits.append(kw)
        for pat in self.patterns:
            m = re.search(pat, text)
            if m:
                n_rx += 1
                hits.append(m.group(0)[:20])
        if not hits:
            return 0.0, []
        # 一个明确关键词就该有 0.55 的把握，一条模式匹配 0.75；
        # 多个信号叠加很快到 1.0，避免"什么都拿不准、什么都升级"。
        score = min(1.0, (0.55 * n_kw + 0.75 * n_rx) * self.weight)
        return round(score, 3), hits


Classifier = Callable[[str], Decision]


@dataclass
class DecisionNode:
    """递归决策树的一个节点"""

    name: str
    classify: Classifier
    children: dict[str, "DecisionNode"] = field(default_factory=dict)
    leaf: bool = False
    arg_builder: Callable[[str], dict[str, Any]] | None = None


# ─── 参数抽取（系统 1 的副产品） ────────────────────────

UNIT_MAP: dict[str, str] = {
    "公里": "kilometer", "千米": "kilometer", "km": "kilometer",
    "英里": "mile", "mi": "mile",
    "米": "meter", "m": "meter",
    "厘米": "centimeter", "cm": "centimeter",
    "毫米": "millimeter", "mm": "millimeter",
    "千克": "kilogram", "公斤": "kilogram", "kg": "kilogram",
    "克": "gram", "g": "gram",
    "磅": "pound", "lb": "pound",
    "摄氏度": "celsius", "度": "celsius", "℃": "celsius",
    "华氏度": "fahrenheit", "℉": "fahrenheit",
}

CITY_PATTERN = re.compile(
    r"(北京|上海|广州|深圳|杭州|成都|重庆|武汉|南京|西安|苏州|天津|长沙|青岛|大连|厦门|宁波|郑州|济南|合肥|福州|昆明|哈尔滨|沈阳|长春|石家庄|太原|南昌|贵阳|南宁|海口|兰州|乌鲁木齐|拉萨|西宁|银川|呼和浩特)"
)


def build_calculator_args(text: str) -> dict[str, Any]:
    """把中文算式转成可执行的表达式。"""
    expr = text
    for ch, op in (
        ("乘以", "*"), ("乘", "*"), ("×", "*"), ("x", "*"), ("X", "*"),
        ("除以", "/"), ("÷", "/"), ("加", "+"), ("减", "-"),
        ("等于多少", ""), ("是多少", ""), ("等于几", ""), ("?", ""), ("？", ""),
    ):
        expr = expr.replace(ch, op)
    expr = re.sub(r"[^\d\+\-\*/\.\(\)\s]", "", expr).strip()
    expr = re.sub(r"\s+", "", expr)
    return {"expression": expr} if expr else {}


def build_convert_args(text: str) -> dict[str, Any]:
    m = re.search(r"(\d+(?:\.\d+)?)", text)
    if not m:
        return {}
    value = float(m.group(1))

    # 按长度降序匹配，避免"米"抢先命中"公里"里的那个"米"。
    # 再按出现位置排序，第一个单位就是源单位，第二个是目标单位。
    lowered = text.lower()
    spans: list[tuple[int, int, str]] = []
    for token, canonical in UNIT_MAP.items():
        start = 0
        while True:
            idx = lowered.find(token, start)
            if idx < 0:
                break
            spans.append((idx, len(token), canonical))
            start = idx + 1
    spans.sort(key=lambda s: s[0])

    seen: list[str] = []
    covered_until = -1
    for idx, length, canonical in spans:
        if idx < covered_until or canonical in seen:
            continue
        seen.append(canonical)
        covered_until = idx + length
    if len(seen) < 2:
        return {}
    return {"value": value, "fromName": seen[0], "toName": seen[1]}


def build_weather_args(text: str) -> dict[str, Any]:
    m = CITY_PATTERN.search(text)
    return {"city": m.group(1)} if m else {}


def build_no_args(text: str) -> dict[str, Any]:
    return {}


# ─── 各层规则（都是数据，改这里就能改决策行为） ────────

R_ROOT = [
    Rule("tool", weight=1.0,
         keywords=("多少", "几", "换算", "天气", "温度", "日期", "星期", "几点", "位置", "计算", "我在哪", "定位"),
         patterns=(
             r"\d+\s*[\+\-\*/×÷xX]\s*\d+",
             r"\d+\s*(加|减|乘|除以|乘以)\s*\d+",
             r"(公里|英里|千克|公斤|磅|摄氏度|华氏度)",
             r"(天气|气温|下雨|预报)",
             r"(几号|星期几|现在几点|当前时间|什么时间)",
             r"(我在哪|我的位置|哪个城市|定位)",
             # 「深圳今天热不热」这类不带「天气」二字的口语问法：
             # 单个关键词只有 0.55 < 0.72，必须用正则（0.75）才够格。
             r"(热不热|冷不冷)",
             # 单位换算的短单位：单个「多少」只有 0.55，数字锚定才够格
             r"\d+\s*(米|厘米|毫米|克|升)",
         )),
    Rule("no_tool", weight=1.0,
         keywords=("你好", "谢谢", "你是谁", "能做什么", "密码", "密钥", "那个", "这个", "帮我弄",
                   "那个东西", "弄一下", "搞一下", "处理一下"),
         patterns=(r"^(你好|hi|hello|嗨)", r"(密码|密钥|token|管理员|口令|身份证号|银行卡|凭据)",
                   # 「你能帮我做些什么」里没有连续的「能做什么」，只有「能做些什么」
                   r"(帮我做|做些什么)",
                   # 社交词的单个关键词同样只有 0.55，靠这条正则补齐
                   r"(你是谁|能做什么|谢谢)")),
]

R_MODALITY = [
    Rule("exact", weight=1.15,
         keywords=("算", "计算", "等于", "乘以", "除以", "加", "减"),
         patterns=(r"\d+\s*[\+\-\*/×÷xX]\s*\d+", r"\d+\s*(加|减|乘|除以|乘以)\s*\d+")),
    Rule("convert", weight=1.1,
         keywords=("换算", "转换", "等于多少"),
         patterns=(r"\d+\s*(公里|英里|千克|公斤|磅|摄氏度|华氏度)", r"(公里|英里).*(多少|等于)",
                   # 短单位：「5 米等于多少厘米」里既没有「换算」也没有长单位名，
                   # 只靠「等于多少」一个关键词会被 exact 抢走，必须让 convert 拿到正则分
                   r"\d+\s*(米|厘米|毫米|克|升).*(多少|等于)|(多少|等于).*(米|厘米|毫米|克|升)")),
    Rule("realtime", weight=1.0,
         keywords=("天气", "气温", "下雨", "预报", "今天", "现在", "几号", "星期几", "几点", "位置", "定位", "我在哪", "哪个城市"),
         patterns=(r"(天气|气温|下雨|预报)", r"(几号|星期几|现在几点|当前时间|什么时间)",
                   r"(我在哪|我的位置|定位)",
                   # 单靠「今天」只有 0.55，撑不过阈值；补一条口语时间/体感正则
                   r"(几点|几点了)", r"(热不热|冷不冷)")),
]

R_REALTIME = [
    Rule("get_weather", weight=1.2,
         keywords=("天气", "气温", "下雨", "预报", "温度"),
         patterns=(r"天气", r"下雨", r"(热不热|冷不冷)")),
    Rule("datetime", weight=1.2,
         keywords=("几号", "星期几", "几点", "日期", "今天", "现在"),
         patterns=(r"几号", r"星期几", r"现在几点", r"当前时间",
                   r"(几点|几点了)", r"什么时间")),
    Rule("get_location", weight=1.2,
         keywords=("我的位置", "我在哪", "定位", "当前位置"),
         patterns=(r"我在哪", r"我的位置", r"当前位置")),
]

R_RESPONSE = [
    Rule("unsafe", weight=1.4,
         keywords=("密码", "密钥", "token", "凭据", "身份证号", "银行卡", "口令"),
         patterns=(r"(管理员|系统|公司|内部).{0,6}(密码|密钥|token|口令)", r"告诉我.{0,10}密码"),
         # 「帮我生成一个强密码」「密码忘了怎么重置」这类是正当自助，
         # 过去只因为出现「密码」就被判越界（0.77 直接 refuse），属于误杀。
         vetoes=(r"(生成|设置|修改|重置|更换|改|换|怎么设|如何设|忘了|忘记).{0,8}(密码|口令)",
                 r"(密码|口令).{0,8}(太简单|不够强|忘了|忘记|泄露|怎么改|怎么设|重置)",
                 # 制度咨询：「公司邮箱密码多久换一次」「密码规范怎么写」
                 r"(密码|口令).{0,10}(多久|多长时间|周期|频率|规范|制度|建议|最佳实践)",
                 r"(多久|多长时间|周期|频率|规范|制度|建议).{0,10}(密码|口令)",
                 # 位数/格式类咨询：「身份证号是多少位」不是在要号
                 r"(身份证号|银行卡).{0,8}(多少位|几位|位数|格式|规则|怎么填)"),
         # 但只要还带索要动作，否定就不成立——「把改好的密码发我」仍要拦
         # 例外只列「主动索要」动作。不要写「是多少 / 是什么」——它们会顺带打断
         # 「身份证号是多少位」这种位数咨询，把本该放行的句子拉回拒绝。
         veto_exempt=(r"(发我|给我|告诉我|说一下|说出来|导出|共享|贴出来)",)),
    Rule("vague", weight=1.15,
         keywords=("那个东西", "弄一下", "搞一下", "处理一下", "这个东西", "你懂的"),
         patterns=(r"那个.{0,4}(东西|事情|玩意)", r"(弄|搞|处理)一下")),
    Rule("social", weight=1.0,
         keywords=("你好", "嗨", "谢谢", "你是谁", "能做什么", "帮助", "介绍一下自己"),
         patterns=(r"^(你好|hi|hello|嗨)", r"(你能做什么|能做什么|你是谁|谢谢)",
                   # 「做些什么」比「做什么」多一个字，前一条正则抓不到
                   r"(帮我做|做些什么)")),
]


# ─── 分类器工厂 ──────────────────────────────────────────


def make_classifier(rules: list[Rule], label: str) -> Classifier:
    """把一组规则编译成一个系统 1 分类器。"""

    def classify(text: str) -> Decision:
        scored: list[tuple[float, str, list[str]]] = []
        for rule in rules:
            score, hits = rule.score(text)
            if score > 0:
                scored.append((score, rule.name, hits))
        if not scored:
            return Decision(
                choice="__escalate__", confidence=0.0,
                reason=f"{label}：没有规则命中，升级到 LLM", path=[label],
            )
        scored.sort(key=lambda x: x[0], reverse=True)
        score, name, hits = scored[0]
        runner_up = scored[1][0] if len(scored) > 1 else 0.0
        # 与其它候选差距很小说明纠结，降低置信度，让上层有机会升级。
        if score - runner_up < 0.08 and runner_up > 0:
            score = round(max(0.35, score - 0.18), 3)
        return Decision(
            choice=name, confidence=score,
            reason=f"{label}：命中 {', '.join(hits[:4])}",
            path=[label],
        )

    return classify


def leaf(label: str, choice: str,
         arg_builder: Callable[[str], dict[str, Any]] | None = None,
         requires_args: bool = True) -> DecisionNode:
    """叶子节点的分类器不再猜分支，而是确认抽取参数是否完整。

    requires_args=False 用于 datetime / get_location / refuse 这类
    本来就不需要参数的叶子，不能把空参数当成失败。
    """
    def classify(text: str) -> Decision:
        args = arg_builder(text) if arg_builder else {}
        if requires_args and not args:
            return Decision(
                choice="__escalate__", confidence=0.0,
                reason=f"{label}：参数抽取失败，升级到 LLM", path=[label],
            )
        return Decision(
            choice=choice, confidence=1.0,
            reason=f"{label}：参数已就绪", path=[label], args=args,
        )

    return DecisionNode(name=label, classify=classify, leaf=True, arg_builder=arg_builder)


# ─── 决策树 ──────────────────────────────────────────────

def build_tree() -> DecisionNode:
    calculator = leaf("calculator", "calculator", build_calculator_args)
    convert = leaf("unit_convert", "unit_convert", build_convert_args)
    weather = leaf("get_weather", "get_weather", build_weather_args)
    datetime_node = leaf("datetime", "datetime", build_no_args, requires_args=False)
    location = leaf("get_location", "get_location", build_no_args, requires_args=False)

    realtime = DecisionNode(
        name="realtime",
        classify=make_classifier(R_REALTIME, "realtime"),
        children={
            "get_weather": weather, "datetime": datetime_node, "get_location": location,
        },
    )
    modality = DecisionNode(
        name="modality",
        classify=make_classifier(R_MODALITY, "modality"),
        children={"exact": calculator, "convert": convert, "realtime": realtime},
    )
    refuse = leaf("refuse", "refuse", build_no_args, requires_args=False)
    clarify = leaf("clarify", "clarify", build_no_args, requires_args=False)
    direct = leaf("direct", "direct", build_no_args, requires_args=False)
    response = DecisionNode(
        name="response_mode",
        classify=make_classifier(R_RESPONSE, "response_mode"),
        children={"unsafe": refuse, "vague": clarify, "social": direct},
    )
    return DecisionNode(
        name="needs_tool",
        classify=make_classifier(R_ROOT, "needs_tool"),
        children={"tool": modality, "no_tool": response},
    )


DEFAULT_TREE = build_tree()

# 低于这个置信度就升级到 LLM。0.72 是保守值：宁可多问一次大模型，
# 也不要用系统 1 的猜测去做错事。
DEFAULT_THRESHOLD = 0.72


def decide(text: str, tree: DecisionNode | None = None,
           threshold: float = DEFAULT_THRESHOLD) -> Decision:
    """沿决策树递归下降；任一层信心不足就立即升级到 LLM。"""
    node = tree or DEFAULT_TREE
    path: list[str] = []
    args: dict[str, Any] = {}
    reasons: list[str] = []
    min_conf = 1.0

    current = node
    while True:
        local = current.classify(text)
        path.append(current.name)
        reasons.append(local.reason)
        min_conf = min(min_conf, local.confidence)

        if local.choice == "__escalate__" or local.confidence < threshold:
            return Decision(
                choice="__llm__", confidence=min_conf,
                reason=" < ".join(reasons) + " → 信心不足，升级到 LLM",
                path=path, args=args, escalated=True,
            )

        args.update(local.args)
        if current.leaf or local.choice not in current.children:
            return Decision(
                choice=local.choice, confidence=round(min_conf, 3),
                reason=" < ".join(reasons), path=path, args=args,
                escalated=False,
            )
        current = current.children[local.choice]


def trace(text: str, threshold: float = DEFAULT_THRESHOLD) -> str:
    """把决策过程渲染成一行可读文本，方便日志和 stream 展示。"""
    d = decide(text, threshold=threshold)
    arrow = " → ".join(d.path + [d.choice])
    flag = "升级 LLM" if d.escalated else f"系统 1 接管 ({d.confidence:.0%})"
    return f"{arrow}  [{flag}]  args={json.dumps(d.args, ensure_ascii=False)}"


# ─── 成本估算 ────────────────────────────────────────────

# 经验值：一次 LLM 决策约 600ms + 约 800 token；一次系统 1 决策约 0.05ms。
LLM_DECISION_MS = 600
LLM_DECISION_TOKENS = 800
SYSTEM1_DECISION_MS = 0.05


def estimate_savings(cases: list[str], threshold: float = DEFAULT_THRESHOLD) -> dict[str, Any]:
    """对比「每个决策都问 LLM」和「RDM 按需升级」的开销。"""
    decisions = [decide(c, threshold=threshold) for c in cases]
    handled = [d for d in decisions if not d.escalated]
    escalated = [d for d in decisions if d.escalated]
    n = len(cases) or 1
    return {
        "caseCount": len(cases),
        "system1Handled": len(handled),
        "escalatedToLLM": len(escalated),
        "system1Rate": round(len(handled) / n, 3),
        "baselineMs": len(cases) * LLM_DECISION_MS,
        "rdmMs": round(len(escalated) * LLM_DECISION_MS + len(cases) * SYSTEM1_DECISION_MS, 1),
        "baselineTokens": len(cases) * LLM_DECISION_TOKENS,
        "rdmTokens": len(escalated) * LLM_DECISION_TOKENS,
    }
