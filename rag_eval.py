"""RAG 系统评估模块 — 参考 all-in-rag 第六章 "RAG 三元组" 方法论

三维 LLM-as-judge 评估:
  1. 上下文相关性 (Context Relevance)  — 检索器: 检索片段是否与问题相关
  2. 忠实度 (Faithfulness)             — 生成器: 答案是否严格基于检索片段 (量化幻觉)
  3. 答案相关性 (Answer Relevance)     — 端到端: 答案是否直接有效回答了问题

用法 (routers/kb.py):
  POST /api/kb/lc/eval  — 对指定 namespace 的评估集 (questions+可选参考答案) 逐条:
                          调 lc_rag.ask 拿到 (question, evidence, answer) 三元组,
                          再用 LLM 打分, 汇总平均分输出评估报告。
"""

from __future__ import annotations

import json
import re
from typing import Any

from deepseek import API_KEY as LLM_API_KEY, API_BASE as LLM_API_BASE, MODEL as LLM_MODEL

ENGINE_NAME = "rag-eval"

# ─── 评估 Prompt (LLM-as-judge, 输出 0-5 分) ───

CONTEXT_PROMPT = """你是 RAG 系统评估专家。请评估【检索上下文】对【用户问题】的上下文相关性。

【用户问题】
{question}

【检索上下文】
{context}

评分标准 (0-5):
5 = 上下文包含直接回答问题所需的核心信息
3 = 上下文与问题相关但信息不完整
1 = 上下文仅有少量关联内容
0 = 上下文与问题完全无关

只输出 JSON: {{"score": <0-5整数>, "reason": "<一句话理由>"}}"""

FAITHFULNESS_PROMPT = """你是 RAG 系统评估专家。请评估【答案】对【检索上下文】的忠实度, 即答案是否严格基于上下文、无捏造内容 (幻觉)。

【检索上下文】
{context}

【答案】
{answer}

评分标准 (0-5):
5 = 答案所有内容均可从上下文直接支撑
3 = 答案主体基于上下文, 含少量推断
1 = 答案大部分内容上下文无法支撑
0 = 答案与上下文矛盾或完全捏造
注意: 模型的拒答 (无法回答类回复) 应给 5 分, 因为拒答本身就是忠实行为。

只输出 JSON: {{"score": <0-5整数>, "reason": "<一句话理由>"}}"""

ANSWER_PROMPT = """你是 RAG 系统评估专家。请评估【答案】对【用户问题】的答案相关性, 即答案是否直接、完整地回答了问题。

【用户问题】
{question}

【答案】
{answer}

评分标准 (0-5):
5 = 答案直接且完整回答了问题
3 = 答案部分回答了问题或较冗长绕远
1 = 答案与问题沾边但未回答
0 = 答非所问
注意: 明确、诚实的拒答 (说明库中无相关内容) 应给 4 分。

只输出 JSON: {{"score": <0-5整数>, "reason": "<一句话理由>"}}"""


def _llm_score(prompt: str) -> dict[str, Any]:
    """单次 LLM 打分, 失败时返回 score=-1 (标记评估失败, 不计入均值)"""
    try:
        from openai import OpenAI

        client = OpenAI(api_key=LLM_API_KEY, base_url=LLM_API_BASE)
        resp = client.chat.completions.create(
            model=LLM_MODEL,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
            max_tokens=4096,
        )
        raw = (resp.choices[0].message.content or "").strip()
        m = re.search(r"\{[\s\S]*\}", raw)
        if not m:
            return {"score": -1, "reason": f"输出无法解析: {raw[:80]}"}
        parsed = json.loads(m.group(0))
        score = int(parsed.get("score", -1))
        if not 0 <= score <= 5:
            return {"score": -1, "reason": f"分数越界: {score}"}
        return {"score": score, "reason": str(parsed.get("reason", ""))[:200]}
    except Exception as e:
        return {"score": -1, "reason": f"评估失败: {e}"}


def evaluate_case(
    question: str,
    context: str,
    answer: str,
) -> dict[str, Any]:
    """对单条 (问题, 上下文, 答案) 三元组执行 RAG 三元组评估"""
    ctx = (context or "(空)")[:1500]
    ans = (answer or "(空)")[:1500]

    context_eval = _llm_score(
        CONTEXT_PROMPT.replace("{question}", question).replace("{context}", ctx)
    )
    faith_eval = _llm_score(
        FAITHFULNESS_PROMPT.replace("{context}", ctx).replace("{answer}", ans)
    )
    answer_eval = _llm_score(
        ANSWER_PROMPT.replace("{question}", question).replace("{answer}", ans)
    )

    return {
        "question": question,
        "contextRelevance": context_eval,
        "faithfulness": faith_eval,
        "answerRelevance": answer_eval,
    }


def evaluate(namespace: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
    """批量评估: 对每个问题调用 lc_rag.ask 生成答案, 再做三元组评分并汇总"""
    from lc_rag import ask as lc_ask, status as lc_status

    st = lc_status(namespace)
    results: list[dict[str, Any]] = []

    for case in cases:
        q = str(case.get("question") or "").strip()
        if not q:
            continue
        rag = lc_ask(namespace, q)
        # 证据上下文 = 答案命中引用的来源片段拼接 (拒答时为空)
        ctx = "\n\n".join(s.get("text", "") for s in rag.get("sources", []))
        triad = evaluate_case(q, ctx, rag.get("answer", ""))
        results.append(
            {
                **triad,
                "answer": rag.get("answer", "")[:300],
                "grounded": rag.get("grounded", False),
                "gate": rag.get("gate", ""),
                "elapsedMs": rag.get("elapsedMs", 0),
            }
        )

    # 汇总均值 (score=-1 的失败项不计入)
    def _avg(key: str) -> float:
        vals = [r[key]["score"] for r in results if r[key]["score"] >= 0]
        return round(sum(vals) / len(vals), 2) if vals else -1

    summary = {
        "engine": ENGINE_NAME,
        "ragEngine": st.get("engine"),
        "ragAvailable": st.get("available"),
        "caseCount": len(results),
        "avgContextRelevance": _avg("contextRelevance"),
        "avgFaithfulness": _avg("faithfulness"),
        "avgAnswerRelevance": _avg("answerRelevance"),
        "groundedRate": (
            round(sum(1 for r in results if r["grounded"]) / len(results), 2)
            if results
            else 0
        ),
        "llmModel": LLM_MODEL,
    }
    return {"summary": summary, "results": results}
