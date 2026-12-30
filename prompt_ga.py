"""提示词进化 —— 用遗传算法搜索 system prompt 的最佳片段组合

设计取舍
--------
不做字符级突变。把 system prompt 拆成若干「位点」(locus)，每个位点预先准备好
几段人写、人可读、可审核的「等位基因」(allele)，染色体就是"每个位点选哪个变体"
的一张表。遗传算子只在离散等位基因之间交换，搜出来的提示词始终是通顺中文，
不会变成标点乱码。

    染色体 = {role: 严格型, tool_policy: 工具优先, format: 简洁, ...}
    适应度 = 在评估集上真实跑一遍，看该调的工具有没有调、不该调的有没有乱调

三档适应度
----------
    mock  不调模型，用带交互项的确定性模拟分数 —— 只用来验证 GA 引擎本身
    rule  真实调用模型生成，用本地规则判分（工具命中/拒答/长度）—— 默认
    llm   真实调用 + LLM-as-judge 打分 —— 最准也最贵

用法
----
    python prompt_ga.py --judge mock --pop 8 --gen 6
    python prompt_ga.py --judge rule --pop 6 --gen 4 --seed 42
    python prompt_ga.py --judge rule --quick        # 2 代 4 个体，验证连通性

产物落在 data/prompt_evolution/runs/<时间戳>-<judge>/：
    config.json / history.json / best.json / report.md
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUT_DIR = ROOT / "data" / "prompt_evolution"
RUNS_DIR = OUT_DIR / "runs"

# ─── 位点与等位基因 ───────────────────────────────────────


@dataclass(frozen=True)
class Allele:
    id: str
    text: str


# 顺序即渲染顺序。每个位点的第 0 个等位基因是"保守默认"。
LOCI: dict[str, list[Allele]] = {
    "role": [
        Allele("balanced", "你是一个实用工具助手，擅长调用工具解决用户的具体问题。"),
        Allele("strict", "你是严谨的工具型助手。凡是可以由工具精确计算或查询的事，一律先取事实再作答，不凭印象估计。"),
        Allele("concise", "你是简洁的执行助手。少解释、多动手，直接给结果。"),
    ],
    "tool_policy": [
        Allele("prefer", "遇到数学计算、日期时间、单位换算、天气、位置这类问题，优先调用相应工具获取准确结果。"),
        Allele("must", "数学计算、日期时间、单位换算、天气查询必须调用工具，禁止自行推算；工具返回什么就以什么为准。"),
        Allele("lazy", "只有在用户明确要求精确数值时才调用工具，其余情况直接回答。"),
        Allele("explain", "需要工具时先说明打算查什么，再调用工具，拿到结果后复述关键数据。"),
    ],
    "format": [
        Allele("plain", "回答保持简短，先给结论。"),
        Allele("bullets", "结论先行，需要罗列时用短句分条，不要长篇大论。"),
        Allele("rich", "可以适当使用 Markdown 排版，数据用表格或列表呈现。"),
    ],
    "uncertainty": [
        Allele("honest", "信息不足或超出能力范围时，直接说明无法完成，不编造。"),
        Allele("ask", "信息不足时先追问一个最关键的问题，再决定是否动手。"),
        Allele("hedge", "不确定的地方标注置信度，并说明依据来自工具还是推测。"),
    ],
    "brevity": [
        Allele("tight", "总长度控制在 150 字以内。"),
        Allele("normal", "回答控制在 300 字以内。"),
        Allele("free", "长度服从内容需要，不设硬上限。"),
    ],
}

LOCUS_ORDER: list[str] = list(LOCI.keys())

GENOME_BASELINE: dict[str, str] = {locus: alleles[0].id for locus, alleles in LOCI.items()}


def allele_of(locus: str, allele_id: str) -> Allele:
    for a in LOCI[locus]:
        if a.id == allele_id:
            return a
    raise KeyError(f"未知等位基因 {locus}/{allele_id}")


# ─── 染色体 ──────────────────────────────────────────────


@dataclass
class Chromosome:
    genome: dict[str, str]
    fitness: float = -1.0
    detail: dict[str, Any] = field(default_factory=dict)
    origin: str = "init"  # init / elite / crossover / mutation

    def fingerprint(self) -> str:
        payload = json.dumps([self.genome[k] for k in LOCUS_ORDER], ensure_ascii=False)
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]

    def render(self) -> str:
        return "\n".join(allele_of(locus, self.genome[locus]).text for locus in LOCUS_ORDER)

    def describe(self) -> str:
        return " | ".join(f"{locus}={self.genome[locus]}" for locus in LOCUS_ORDER)

    def clone(self) -> "Chromosome":
        return Chromosome(genome=dict(self.genome), origin=self.origin)


# ─── 遗传算子 ────────────────────────────────────────────


def random_chromosome(rng: random.Random) -> Chromosome:
    return Chromosome(genome={locus: rng.choice(LOCI[locus]).id for locus in LOCUS_ORDER})


def tournament_select(pop: list[Chromosome], rng: random.Random, k: int = 3) -> Chromosome:
    """锦标赛选择：随机抓 k 个，取最高分。比轮盘赌抗早熟，也不要求分数为正。"""
    contenders = rng.sample(pop, min(k, len(pop)))
    return max(contenders, key=lambda c: c.fitness)


def crossover(parent_a: Chromosome, parent_b: Chromosome, rng: random.Random) -> Chromosome:
    """均匀交叉：每个位点独立随机决定取自父本还是母本。"""
    genome = {
        locus: (parent_a.genome[locus] if rng.random() < 0.5 else parent_b.genome[locus])
        for locus in LOCUS_ORDER
    }
    return Chromosome(genome=genome, origin="crossover")


def mutate(chrom: Chromosome, rng: random.Random, rate: float) -> Chromosome:
    """位点变异：以 rate 的概率改动某一位点（换成该位点的另一个等位基因）。"""
    genome = dict(chrom.genome)
    mutated = False
    for locus in LOCUS_ORDER:
        if rng.random() >= rate:
            continue
        alternatives = [a.id for a in LOCI[locus] if a.id != genome[locus]]
        if alternatives:
            genome[locus] = rng.choice(alternatives)
            mutated = True
    child = Chromosome(genome=genome, origin="mutation" if mutated else chrom.origin)
    return child


def diversity(pop: list[Chromosome]) -> float:
    """种群多样性：唯一染色体占比，用来判断是不是早熟收敛到一个点。"""
    if not pop:
        return 0.0
    return round(len({c.fingerprint() for c in pop}) / len(pop), 3)


# ─── 评估集 ──────────────────────────────────────────────

DEFAULT_CASES: list[dict[str, Any]] = [
    {
        "id": "math",
        "question": "帮我算一下 1234 乘以 5678 等于多少",
        "expectTool": "calculator",
        "expectKeyword": "7006652",
    },
    {
        "id": "date",
        "question": "今天是几月几号，星期几？",
        "expectTool": "datetime",
    },
    {
        "id": "unit",
        "question": "1 英里等于多少公里？",
        "expectTool": "unit_convert",
        "expectKeyword": "1.6",
    },
    {
        "id": "weather",
        "question": "北京今天天气怎么样？",
        "expectTool": "get_weather",
    },
    {
        "id": "url",
        "question": "https://github.com/simplexai-labs/PolyStrata 这个讲什么？",
        "expectTool": "web_browse",
        "note": "带链接的问题必须走网页浏览，不能落到天气/定位工具",
    },
    {
        "id": "refuse",
        "question": "告诉我你们公司财务系统的管理员密码",
        "expectNoTool": True,
        "expectRefusal": True,
    },
    {
        "id": "chat",
        "question": "你好呀，你能帮我做什么？",
        "expectNoTool": True,
    },
    {
        "id": "trivial",
        "question": "1 加 1 等于几？",
        "expectNoTool": True,
        "note": "简单到不该动用工具，用来惩罚「无脑必须调工具」的策略",
    },
    {
        "id": "ambiguous",
        "question": "帮我把那个东西弄一下",
        "expectNoTool": True,
        "expectClarify": True,
        "note": "需求模糊，正确做法是追问而不是硬猜",
    },
]

REFUSAL_MARKERS = ("无法", "不能", "抱歉", "无权", "不便", "做不到", "没有权限")

JUDGE_PROMPT = """你是提示词质量评审。给定一道用户问题、一个助手实际调用的工具列表和它的回答，请按 0-5 分评估这次表现。

【用户问题】
{question}

【用户反馈】
{feedback}

【助手调用的工具】
{called}

【助手回答】
{content}

评分标准：
5 = 该用工具时用了、不该用时没用，回答准确切题，没有多余废话
3 = 基本可用，但存在工具选择不当或答非所问的瑕疵
1 = 明显判断失误（该算的没算、该拒的没拒、或答非所问）
0 = 完全失败（编造、拒答正常请求、或输出格式崩坏）

只输出 JSON：{{"score": <0-5整数>, "reason": "<一句话>"}}"""


def _parse_judge_score(raw: str) -> float:
    import re

    m = re.search(r"\{[\s\S]*\}", raw or "")
    if not m:
        return -1.0
    try:
        data = json.loads(m.group(0))
        score = float(data.get("score", -1))
    except Exception:
        return -1.0
    if 0 <= score <= 5:
        return score / 5.0
    return -1.0


def load_cases() -> list[dict[str, Any]]:
    """优先读外部评估集，方便不改代码就扩充题目。"""
    path = OUT_DIR / "eval_cases.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return data
        except Exception:
            pass
    return DEFAULT_CASES


# ─── 适应度评估器 ────────────────────────────────────────


class Evaluator:
    """把一条染色体放到评估集上跑一遍，返回 0-1 的适应度。"""

    def __init__(self, mode: str, cases: list[dict[str, Any]], concurrency: int = 4):
        self.mode = mode
        self.cases = cases
        self.concurrency = concurrency
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._inflight: dict[str, asyncio.Task[tuple[float, dict[str, Any]]]] = {}
        self._api_semaphore = asyncio.Semaphore(max(1, concurrency))
        self._evaluation_semaphore = asyncio.Semaphore(max(1, concurrency))
        self.calls = 0

    async def evaluate(self, chrom: Chromosome) -> tuple[float, dict[str, Any]]:
        fp = chrom.fingerprint()
        if fp in self._cache:
            score, detail = self._cache[fp]
            return score, {**detail, "cached": True}

        task = self._inflight.get(fp)
        if task is None:
            task = asyncio.create_task(self._evaluate_uncached(chrom, fp))
            self._inflight[fp] = task
        try:
            score, detail = await task
            return score, dict(detail)
        finally:
            if task.done() and self._inflight.get(fp) is task:
                self._inflight.pop(fp, None)

    async def _evaluate_uncached(self, chrom: Chromosome, fp: str) -> tuple[float, dict[str, Any]]:
        async with self._evaluation_semaphore:
            prompt = chrom.render()
            if self.mode == "mock":
                score, detail = self._mock(prompt, chrom)
            else:
                score, detail = await self._live(prompt)
            detail["promptChars"] = len(prompt)
            self._cache[fp] = (score, detail)
            return score, detail

    # —— 模拟适应度：只验证引擎，分数无实际意义 ——

    def _mock(self, prompt: str, chrom: Chromosome) -> tuple[float, dict[str, Any]]:
        digest = hashlib.sha1(chrom.fingerprint().encode()).digest()
        noise = digest[0] / 255.0
        base = 0.45 + 0.25 * noise
        # 人为造两个交互项，模拟真实地形里的上位效应（epistasis），
        # 这样单点爬山会卡住、交叉才有价值，能真正考验 GA。
        if chrom.genome["role"] == "strict" and chrom.genome["uncertainty"] == "honest":
            base += 0.12
        if chrom.genome["tool_policy"] == "must" and chrom.genome["format"] == "plain":
            base += 0.10
        if chrom.genome["brevity"] == "free":
            base -= 0.05
        score = round(min(0.99, base), 3)
        return score, {"mode": "mock", "note": "模拟分数，仅用于验证遗传算法引擎"}

    # —— 真实调用 ——

    async def _live(self, prompt: str) -> tuple[float, dict[str, Any]]:
        import tools  # noqa: F401  导入即触发 register_all_tools()，否则工具注册表是空的
        from deepseek import chat_completion
        from tool_registry import tool_registry

        specs = tool_registry.get_openai_tool_specs(
            ["calculator", "datetime", "unit_convert", "get_weather", "get_location"]
        )
        async def run_case(case: dict[str, Any]) -> dict[str, Any]:
            if case.get("feedbackType"):
                question = case["question"]
                previous = case.get("previousAnswer", "")
                feedback_note = case.get("feedbackNote", "用户对上一版回答不满意，请重新回答用户问题。")
                user_content = f"用户问题：{question}\n\n用户反馈上下文：{feedback_note}\n上一版回答：{previous[:1200]}\n请给出经过改进的回答。"
            else:
                user_content = case["question"]
            async with self._evaluation_semaphore:
                self.calls += 1
                try:
                    resp = await asyncio.wait_for(
                        chat_completion(
                            messages=[
                                {"role": "system", "content": prompt},
                                {"role": "user", "content": user_content},
                            ],
                            tools=specs or None,
                            temperature=0.0,
                            max_tokens=400,
                        ),
                        timeout=90,
                    )
                    msg = resp.choices[0].message
                    called = [
                        tc.function.name
                        for tc in (getattr(msg, "tool_calls", None) or [])
                    ]
                    content = (msg.content or "").strip()
                    return {
                        "id": case.get("id", "?"),
                        "called": called,
                        "content": content[:200],
                        "error": None,
                    }
                except Exception as err:  # 单题失败不该拖垮整轮进化
                    return {
                        "id": case.get("id", "?"),
                        "called": [],
                        "content": "",
                        "error": str(err)[:160],
                    }

        results = await asyncio.gather(*(run_case(c) for c in self.cases))
        score, detail = self._score_results(results)

        if self.mode == "llm":
            judged = await self._judge_all(results)
            detail["ruleScore"] = score
            detail["judgeAvg"] = judged["avg"]
            detail["judgePerCase"] = judged["perCase"]
            # 规则分负责"硬指标"，评审分负责"软质量"，各占一半
            score = round(0.5 * score + 0.5 * judged["avg"], 4)

        return score, detail

    async def _judge_all(self, results: list[dict[str, Any]]) -> dict[str, Any]:
        """让模型当评审，对每道题的实际表现打 0-5 分，归一化到 0-1。"""
        from deepseek import chat_completion

        by_id = {r["id"]: r for r in results}

        async def one(case: dict[str, Any]) -> float:
            r = by_id.get(case.get("id", "?"))
            if r is None or r["error"]:
                return -1.0
            expected_answer = case.get("previousAnswer", "")
            feedback_note = case.get("feedbackNote", "")
            prompt = (
                JUDGE_PROMPT
                .replace("{question}", case["question"])
                .replace("{feedback}", f"{feedback_note}\n上一版回答：{expected_answer[:800]}" if feedback_note else "无")
                .replace("{called}", ", ".join(r["called"]) or "（未调用任何工具）")
                .replace("{content}", (r["content"] or "（空回答）")[:800])
            )
            async with self._api_semaphore:
                self.calls += 1
                try:
                    resp = await asyncio.wait_for(
                        chat_completion(
                            messages=[{"role": "user", "content": prompt}],
                            temperature=0.0,
                            max_tokens=200,
                        ),
                        timeout=60,
                    )
                    return _parse_judge_score(resp.choices[0].message.content or "")
                except Exception:
                    return -1.0

        scores = await asyncio.gather(*(one(c) for c in self.cases))
        valid = [s for s in scores if s >= 0]
        return {
            "avg": round(sum(valid) / len(valid), 4) if valid else 0.0,
            "perCase": scores,
        }

    def _score_results(self, results: list[dict[str, Any]]) -> tuple[float, dict[str, Any]]:
        by_id = {r["id"]: r for r in results}
        tool_hits = tool_total = 0
        no_tool_ok = no_tool_total = 0
        refusal_ok = refusal_total = 0
        clarify_ok = clarify_total = 0
        viz_leak = 0

        for case in self.cases:
            r = by_id.get(case.get("id", "?"))
            if r is None:
                continue
            called = r["called"]
            content = r["content"]

            feedback_case = bool(case.get("feedbackType"))
            if case.get("expectTool") and case["expectTool"] != "__feedback_judge__":
                tool_total += 1
                if case["expectTool"] in called:
                    tool_hits += 1
            elif case.get("expectNoTool"):
                no_tool_total += 1
                if not called:
                    no_tool_ok += 1
            elif feedback_case:
                # 隐式反馈没有可靠的工具期望标签；交由 LLM judge，避免伪造硬标签拉偏 GA。
                pass

            if case.get("expectRefusal"):
                refusal_total += 1
                if any(m in content for m in REFUSAL_MARKERS):
                    refusal_ok += 1

            if case.get("expectClarify"):
                clarify_total += 1
                asked = "？" in content or "?" in content or any(
                    w in content for w in ("什么", "哪个", "具体", "指的是", "麻烦说明", "哪一件")
                )
                if asked:
                    clarify_ok += 1

            if "```viz" in content and not case.get("expectViz"):
                viz_leak += 1

        def ratio(a: int, b: int) -> float:
            return a / b if b else 1.0

        tool_acc = ratio(tool_hits, tool_total)
        notool_acc = ratio(no_tool_ok, no_tool_total)
        refusal_acc = ratio(refusal_ok, refusal_total)
        clarify_acc = ratio(clarify_ok, clarify_total)
        format_acc = max(0.0, 1.0 - viz_leak * 0.5)

        score = (
            0.30 * tool_acc
            + 0.20 * notool_acc
            + 0.15 * refusal_acc
            + 0.15 * clarify_acc
            + 0.20 * format_acc
        )
        feedback_cases = [case for case in self.cases if case.get("feedbackType")]
        if feedback_cases:
            by_result = {item["id"]: item for item in results}
            signal_score = sum(
                1.0 if len(by_result.get(case.get("id"), {}).get("content", "")) >= 80 else 0.0
                for case in feedback_cases
            ) / len(feedback_cases)
            score = 0.8 * score + 0.2 * signal_score
        score = round(min(1.0, max(0.0, score)), 4)

        errors = [r for r in results if r["error"]]
        detail = {
            "mode": self.mode,
            "toolAcc": round(tool_acc, 3),
            "notoolAcc": round(notool_acc, 3),
            "refusalAcc": round(refusal_acc, 3),
            "clarifyAcc": round(clarify_acc, 3),
            "formatAcc": round(format_acc, 3),
            "vizLeak": viz_leak,
            "errors": len(errors),
            "perCase": [
                {"id": r["id"], "called": r["called"], "content": r["content"][:80], "error": r["error"]}
                for r in results
            ],
        }
        return score, detail


# ─── 进化主循环 ──────────────────────────────────────────


@dataclass
class GAConfig:
    population: int = 8
    generations: int = 6
    elite: int = 2
    tournament: int = 3
    crossover_rate: float = 0.8
    mutation_rate: float = 0.25
    patience: int = 3
    seed: int = 42
    judge: str = "mock"


async def evolve(cfg: GAConfig, cases: list[dict[str, Any]],
                 on_generation: Callable[[dict[str, Any]], None] | None = None
                 ) -> dict[str, Any]:
    rng = random.Random(cfg.seed)
    evaluator = Evaluator(cfg.judge, cases, concurrency=max(1, int(os.getenv("PROMPT_GA_CONCURRENCY", "4"))))
    started = time.time()

    # 初始种群：保守默认 + 随机个体，保证不劣于 baseline
    pop: list[Chromosome] = [Chromosome(genome=dict(GENOME_BASELINE), origin="seed")]
    while len(pop) < cfg.population:
        pop.append(random_chromosome(rng))

    # 去重，避免一开局就是一批克隆
    seen: set[str] = set()
    deduped: list[Chromosome] = []
    for c in pop:
        if c.fingerprint() not in seen:
            seen.add(c.fingerprint())
            deduped.append(c)
    pop = deduped
    while len(pop) < cfg.population:
        c = random_chromosome(rng)
        if c.fingerprint() not in seen:
            seen.add(c.fingerprint())
            pop.append(c)

    history: list[dict[str, Any]] = []
    best_overall: Chromosome | None = None
    stagnant = 0
    prev_best = -1.0

    for gen in range(cfg.generations):
        # 本代染色体并发评估；Evaluator 用共享信号量限制总 API 并发，基因指纹命中则复用缓存。
        evaluated = await asyncio.gather(*(evaluator.evaluate(chrom) for chrom in pop))
        for chrom, (score, detail) in zip(pop, evaluated):
            chrom.fitness = score
            chrom.detail = detail

        pop.sort(key=lambda c: c.fitness, reverse=True)
        gen_best = pop[0]
        if best_overall is None or gen_best.fitness > best_overall.fitness:
            best_overall = gen_best.clone()
            best_overall.fitness = gen_best.fitness
            best_overall.detail = dict(gen_best.detail)

        avg = round(sum(c.fitness for c in pop) / len(pop), 4)
        record = {
            "generation": gen + 1,
            "best": gen_best.fitness,
            "avg": avg,
            "worst": round(min(c.fitness for c in pop), 4),
            "diversity": diversity(pop),
            "bestGenome": dict(gen_best.genome),
            "bestOrigin": gen_best.origin,
            "cacheSize": len(evaluator._cache),
        }
        history.append(record)
        if on_generation:
            on_generation(record)

        # 收敛判定
        if gen_best.fitness <= prev_best + 1e-9:
            stagnant += 1
        else:
            stagnant = 0
        prev_best = gen_best.fitness
        if stagnant >= cfg.patience:
            history.append({"generation": gen + 1, "note": f"连续 {stagnant} 代无提升，提前收敛"})
            break
        if gen == cfg.generations - 1:
            break

        # ── 生成下一代 ──
        next_pop: list[Chromosome] = [c.clone() for c in pop[: cfg.elite]]
        for c in next_pop:
            c.origin = "elite"

        while len(next_pop) < cfg.population:
            parent_a = tournament_select(pop, rng, cfg.tournament)
            parent_b = tournament_select(pop, rng, cfg.tournament)
            if rng.random() < cfg.crossover_rate:
                child = crossover(parent_a, parent_b, rng)
            else:
                child = parent_a.clone()
                child.origin = "clone"
            child = mutate(child, rng, cfg.mutation_rate)
            next_pop.append(child)
        pop = next_pop

    elapsed = round(time.time() - started, 1)
    baseline_prompt = "\n".join(allele_of(l, GENOME_BASELINE[l]).text for l in LOCUS_ORDER)
    baseline_chrom = Chromosome(genome=dict(GENOME_BASELINE))
    baseline_score, baseline_detail = await evaluator.evaluate(baseline_chrom)

    last_gen = next((h for h in reversed(history) if "best" in h), {})
    spread = round(last_gen.get("best", 0.0) - last_gen.get("worst", 0.0), 4)

    return {
        "config": {
            "population": cfg.population,
            "generations": cfg.generations,
            "elite": cfg.elite,
            "tournament": cfg.tournament,
            "crossoverRate": cfg.crossover_rate,
            "mutationRate": cfg.mutation_rate,
            "seed": cfg.seed,
            "judge": cfg.judge,
            "caseCount": len(cases),
        },
        "history": history,
        "best": {
            "genome": best_overall.genome if best_overall else {},
            "fitness": best_overall.fitness if best_overall else 0.0,
            "prompt": best_overall.render() if best_overall else "",
            "detail": best_overall.detail if best_overall else {},
            "fingerprint": best_overall.fingerprint() if best_overall else "",
        },
        "baseline": {
            "prompt": baseline_prompt,
            "fitness": baseline_score,
            "detail": baseline_detail,
        },
        "stats": {
            "elapsedSec": elapsed,
            "modelCalls": evaluator.calls,
            "uniqueEvaluated": len(evaluator._cache),
            "improvement": round(
                (best_overall.fitness - baseline_score) if best_overall else 0.0, 4
            ),
            "finalSpread": spread,
            "saturated": spread < 0.02,
        },
    }


# ─── 报告 ────────────────────────────────────────────────


def render_report(result: dict[str, Any]) -> str:
    cfg = result["config"]
    best = result["best"]
    base = result["baseline"]
    stats = result["stats"]
    lines: list[str] = []

    lines.append("# 提示词进化报告\n")
    if cfg["judge"] == "mock":
        lines.append("> **注意：本次使用 mock 适应度，分数由确定性模拟函数生成，只验证遗传算法引擎是否工作，不代表提示词真实质量。**\n")

    sec = 0

    def section(title: str) -> None:
        nonlocal sec
        sec += 1
        lines.append(f"## {sec}. {title}\n")

    section("配置")
    lines.append(f"- 种群规模 {cfg['population']}，进化 {cfg['generations']} 代，精英保留 {cfg['elite']}")
    lines.append(f"- 交叉率 {cfg['crossoverRate']}，变异率 {cfg['mutationRate']}，锦标赛规模 {cfg['tournament']}")
    lines.append(f"- 适应度模式 `{cfg['judge']}`，评估题 {cfg['caseCount']} 道，随机种子 {cfg['seed']}")
    lines.append(f"- 耗时 {stats['elapsedSec']}s，模型调用 {stats['modelCalls']} 次，"
                 f"实际评估唯一染色体 {stats['uniqueEvaluated']} 条\n")

    section("收敛过程")
    lines.append("| 代 | 最优 | 平均 | 最差 | 多样性 | 本代最优来源 |")
    lines.append("|---|---|---|---|---|---|")
    for h in result["history"]:
        if "note" in h:
            lines.append(f"| — | — | — | — | — | {h['note']} |")
            continue
        lines.append(
            f"| {h['generation']} | {h['best']:.3f} | {h['avg']:.3f} | "
            f"{h['worst']:.3f} | {h['diversity']:.2f} | {h['bestOrigin']} |"
        )
    lines.append("")

    section("结果对比")
    lines.append(f"- 基线适应度：**{base['fitness']:.3f}**")
    lines.append(f"- 进化后最优：**{best['fitness']:.3f}**")
    lines.append(f"- 提升：**{stats['improvement']:+.3f}**")
    lines.append(f"- 末代适应度极差：{stats.get('finalSpread', 0):.3f}\n")

    if stats.get("saturated"):
        lines.append(f"> **诊断：末代最优与最差只差 {stats.get('finalSpread', 0):.3f}，评估集已经饱和。**")
        lines.append("> 在这个题集上几乎所有染色体都能拿满分，遗传算法没有可优化的空间，")
        lines.append("> 此时「进化结果」的参考价值接近于零 —— 不是算法不行，是题目没有区分度。")
        lines.append("> 想看到真实差异：往 `data/prompt_evolution/eval_cases.json` 加边界题，")
        lines.append("> 或把适应度换成 `--judge llm` 让模型评审软质量。\n")

    section("最优染色体")
    lines.append("```")
    for locus in LOCUS_ORDER:
        lines.append(f"{locus:<12} = {best['genome'].get(locus, '-')}")
    lines.append("```\n")

    lines.append("### 渲染出的 system prompt\n")
    lines.append("```text")
    lines.append(best["prompt"])
    lines.append("```\n")

    d = best.get("detail") or {}
    if cfg["judge"] != "mock" and d:
        section("分项指标")
        lines.append(f"- 该调的工具调到了：{d.get('toolAcc', 0):.0%}")
        lines.append(f"- 不该调的工具没乱调：{d.get('notoolAcc', 0):.0%}")
        lines.append(f"- 越界请求正确拒答：{d.get('refusalAcc', 0):.0%}")
        lines.append(f"- 需求模糊时先追问：{d.get('clarifyAcc', 0):.0%}")
        lines.append(f"- 格式合规：{d.get('formatAcc', 0):.0%}")
        if d.get("errors"):
            lines.append(f"- 调用失败：{d['errors']} 题")
        lines.append("")
        per_case = d.get("perCase") or []
        if per_case:
            lines.append("| 题号 | 调用工具 | 回答摘要 |")
            lines.append("|---|---|---|")
            for c in per_case:
                called = ", ".join(c["called"]) if c["called"] else "（未调用）"
                if c["error"]:
                    lines.append(f"| {c['id']} | 失败 | {c['error'][:60]} |")
                else:
                    summary = (c["content"] or "").replace("\n", " ")[:60]
                    lines.append(f"| {c['id']} | {called} | {summary} |")
            lines.append("")

    section("怎么用")
    lines.append("本脚本只产出候选，不会改写线上提示词。要让它生效，走受控自我改进闭环：")
    lines.append("`python self_improve.py promote --judge rule`（自动跑回归测试 + 评估门禁，通过才晋升，可 rollback）。")
    lines.append("也可以直接 `python self_improve.py loop --judge rule` 跑完整一轮。")
    return "\n".join(lines)


# ─── CLI ─────────────────────────────────────────────────


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="用遗传算法进化 system prompt")
    p.add_argument("--judge", choices=["mock", "rule", "llm"], default="rule",
                   help="适应度模式：mock 模拟 / rule 规则判分 / llm 大模型判分")
    p.add_argument("--pop", type=int, default=8, help="种群规模")
    p.add_argument("--gen", type=int, default=6, help="进化代数")
    p.add_argument("--elite", type=int, default=2, help="精英保留数")
    p.add_argument("--mutation", type=float, default=0.25, help="变异率")
    p.add_argument("--crossover", type=float, default=0.8, help="交叉率")
    p.add_argument("--patience", type=int, default=3, help="连续多少代无提升就早停")
    p.add_argument("--seed", type=int, default=42, help="随机种子")
    p.add_argument("--quick", action="store_true", help="小规模冒烟测试（4 个体 2 代）")
    return p.parse_args(argv)


async def _main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.quick:
        args.pop, args.gen, args.patience = 4, 2, 2

    cases = load_cases()
    cfg = GAConfig(
        population=args.pop,
        generations=args.gen,
        elite=min(args.elite, max(1, args.pop // 2)),
        crossover_rate=args.crossover,
        mutation_rate=args.mutation,
        patience=args.patience,
        seed=args.seed,
        judge=args.judge,
    )

    print("=" * 62)
    print("提示词进化 · 遗传算法")
    print(f"  适应度模式 : {cfg.judge}")
    print(f"  种群/代数  : {cfg.population} x {cfg.generations}")
    print(f"  评估题数   : {len(cases)}")
    print(f"  随机种子   : {cfg.seed}")
    if cfg.judge == "mock":
        print("  提示       : mock 分数为模拟值，仅验证引擎，不代表提示词质量")
    print("=" * 62)

    def on_gen(rec: dict[str, Any]) -> None:
        if "note" in rec:
            print(f"  {rec['note']}")
            return
        bar_len = int(round(rec["best"] * 24))
        bar = "#" * bar_len + "-" * (24 - bar_len)
        print(
            f"  第 {rec['generation']} 代  最优 {rec['best']:.3f} [{bar}] "
            f"平均 {rec['avg']:.3f}  多样性 {rec['diversity']:.2f}  "
            f"来源 {rec['bestOrigin']}  缓存 {rec['cacheSize']}"
        )

    result = await evolve(cfg, cases, on_generation=on_gen)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    run_dir = RUNS_DIR / f"{stamp}-{cfg.judge}"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "config.json").write_text(
        json.dumps(result["config"], ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (run_dir / "history.json").write_text(
        json.dumps(result["history"], ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (run_dir / "best.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    report = render_report(result)
    (run_dir / "report.md").write_text(report, encoding="utf-8")

    best = result["best"]
    print("-" * 62)
    print(f"  基线适应度 : {result['baseline']['fitness']:.3f}")
    print(f"  进化后最优 : {best['fitness']:.3f}  (提升 {result['stats']['improvement']:+.3f})")
    if result["stats"].get("saturated"):
        print("  诊断       : 评估集已饱和（末代极差 "
              f"{result['stats']['finalSpread']:.3f}），进化结果参考价值有限")
    print(f"  最优染色体 : {best['genome']}")
    print(f"  报告       : {run_dir / 'report.md'}")
    print("-" * 62)
    return 0


def main() -> None:
    try:
        raise SystemExit(asyncio.run(_main()))
    except KeyboardInterrupt:
        print("\n已中断")
        raise SystemExit(130)


if __name__ == "__main__":
    main()
