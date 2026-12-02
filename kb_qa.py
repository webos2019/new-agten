"""
KbQA — 知识库受控问答 (grounded QA with abstention)

核心约束: 只允许用知识库里检索到的内容回答, 检索不到就明确说"不存在",
绝不允许模型用自己的参数化知识补全。

四层拒答门控 (任一不过即拒答, 顺序执行、越早越省成本):
  G1 检索无结果            → 直接拒答, 不调 LLM
  G2 最高分 < MIN_SCORE    → 直接拒答, 不调 LLM (噪声问题在此拦截)
  G3 LLM 自评 grounded=false → 拒答 (证据不足以支撑回答)
  G4 LLM 未引用任何片段      → 拒答 (答案无出处, 视为幻觉)

为什么需要 G3+G4 两层:
  G2 只能挡住"字面完全不相关"的问题。用户问的词汇与知识库有重合、
  但语义上问的是另一件事时, 检索分可能不低 (如库里讲"苹果手机",
  用户问"苹果好吃吗")。这类必须靠 LLM 读证据后自评, 再由 G4 兜底
  校验引用合法性 —— 单靠 prompt 说"不确定就说不知道"并不可靠。

检索质量优化:
  - LLM 查询扩展: 检索前把问题改写成 2 个检索变体 (同义改写 + 关键词短语),
    多路召回取最大分, 弥补 hash 向量语义能力不足 (默认开启)
  - 近重复抑制: 相似证据块去重, 保证送入 LLM 的证据多样性 (见 knowledge_base)

配置 (.env):
  RAG_QUERY_EXPAND=1        查询扩展开关 (0/off/false 关闭)
  RAG_EXPAND_VARIANTS=2     变体数量上限 (0-4)
  RAG_HYDE=0                HyDE 假设性文档检索 (默认关, 语义向量模式下建议开)

输出永远包含: answer / grounded / citations / reason / top_score
拒答时 grounded=false, answer 为统一话术, reason 说明卡在哪一层。
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Any

from dotenv import load_dotenv

from knowledge_base import kb_store, get_kb_namespace, search_strategy_tag
from deepseek import chat_completion

load_dotenv()


# ─── 配置 ──────────────────────────────────────────────

# 检索层: 取多少候选给 LLM 做证据
RETRIEVAL_TOP_K = 5

# G2 门控: 检索最高分低于此值直接拒答, 不走 LLM (省成本)
# 0.18 是混合检索下的经验值: 低于它基本是纯噪声匹配
# 高于它的灰区 (词面有重合但语义存疑) 交给 LLM 二次裁决, 比一刀切更准
GRAY_ZONE_SCORE = 0.18

# 单条证据送进 LLM 的字符上限 (控制 context 膨胀)
MAX_EVIDENCE_CHARS = 800

# 答案里允许引用的最多片段数
MAX_CITATIONS = 3

# ─── 查询扩展 (检索召回优化) ──────────────────────────
# LLM 先把问题改写成检索变体 (同义改写 + 关键词短语), 多路召回取最大分。
# hash 向量语义能力弱 (字符 n-gram, 无同义泛化), 扩展能把"问法不同"的
# 表述拉回与库内文本重合的词面, 是召回率提升最大的一项。
QUERY_EXPAND_ENABLED = (os.getenv("RAG_QUERY_EXPAND", "1") or "1").strip().lower() not in (
    "0", "off", "false", "no",
)
EXPAND_VARIANTS = max(0, min(int(os.getenv("RAG_EXPAND_VARIANTS", "2") or 2), 4))
MIN_EXPAND_QUESTION_CHARS = 4   # 问题过短时扩展没有意义, 直接跳过

_EXPAND_PROMPT = """你是知识库检索查询优化器。把用户问题改写成用于向量检索的变体, 提高召回率。

要求:
- 变体1: 换一种问法 (同义改写, 保持语义一致)
- 变体2: 提取问题的核心关键词, 组成检索短语
- 不引入原问题没有的意图; 每个变体不超过 40 字
- 只输出一个 JSON 对象, 不要任何其他文字, 不要 markdown 代码块

输出格式:
{"variants": ["变体1", "变体2"]}"""

# ─── HyDE (假设性文档嵌入, 默认关闭) ────────────────────
# 让 LLM 先写一段"假设性答案", 用它作为额外检索查询。
# 收益依赖 embedding 的语义泛化能力: hash 字符 n-gram 向量下收益有限,
# EMBEDDING_MODE=api (语义向量) 时建议开启。
HYDE_ENABLED = (os.getenv("RAG_HYDE", "0") or "0").strip().lower() in ("1", "on", "true", "yes")

_HYDE_PROMPT = """针对下面的问题, 直接写一段 80~120 字的假设性答案段落 (HyDE)。

要求:
- 假设答案成立的场景下, 真实资料里可能出现的表述与关键词都要出现
- 不解释你在做什么, 不加引号, 只输出段落本身
- 保持与问题相同的语言"""

# 拒答统一话术
ABSTAIN_ANSWER = "知识库中不存在相关信息。"


# ─── 查询扩展提速: 变体缓存 + 请求超时上限 ──────────────
# sensenova-6.8-flash-lite 的 expand 延迟波动大 (实测 1.2~8s, 偶发 30s+ 卡死),
# 变体只与问题本身有关 (与库内容无关), 缓存命中即可跳过整次 LLM 调用;
# 超时上限兜住最坏情况, 超时按"扩展失败"处理 (回退无变体检索, 与现有降级路径一致)。
EXPAND_TIMEOUT = float(os.getenv("RAG_EXPAND_TIMEOUT", "8") or 8)   # 扩展请求超时上限 (秒)
EXPAND_CACHE_TTL = 3600                                             # 变体缓存有效期 (秒)
EXPAND_CACHE_MAX = 256                                              # 变体缓存最多条数 (LRU)

# 受控问答的判定/生成请求超时上限。推理模型思考过程长, 网关偶发几十秒无响应,
# 不设上限前端会一直转圈, 用户体感就是"没有回复"。超时按失败返回, 让用户能重试。
QA_LLM_TIMEOUT = float(os.getenv("RAG_QA_TIMEOUT", "90") or 90)     # 判定/生成请求超时上限 (秒)
_EXPAND_CACHE: "OrderedDict[str, tuple[float, list[str]]]" = OrderedDict()

# ─── 答案缓存 (指纹验证 LRU + TTL) ─────────────────────
# 命中条件: 同 namespace + 同问题 + 同 top_k, 且库指纹 (KnowledgeBaseStore.get_fingerprint,
# 文档级元数据哈希) 未变。上传/删除/同量替换文档都会改变指纹, 缓存自动整体失效,
# 不会返回过期答案; 拒答结果同样缓存 (G3 拒答也要走完整 LLM 调用, 是最贵的一类)。
QA_CACHE_TTL = 1800                                                 # 答案缓存有效期 (秒)
QA_CACHE_MAX = 128                                                  # 答案缓存最多条数 (LRU)
_QA_CACHE: "OrderedDict[tuple[str, str, int], tuple[float, str, QAResult]]" = OrderedDict()


def _qa_cache_get(key: tuple[str, str, int], fingerprint: str) -> QAResult | None:
    """取缓存答案; 过期或库指纹变化时清除该条目并返回 None"""
    entry = _QA_CACHE.get(key)
    if entry is None:
        return None
    ts, fp, result = entry
    if time.time() - ts > QA_CACHE_TTL or fp != fingerprint:
        _QA_CACHE.pop(key, None)
        return None
    _QA_CACHE.move_to_end(key)
    return result


def _qa_cache_put(key: tuple[str, str, int], fingerprint: str, result: QAResult) -> None:
    """写入缓存答案 (LRU 淘汰最旧条目)"""
    _QA_CACHE[key] = (time.time(), fingerprint, result)
    _QA_CACHE.move_to_end(key)
    while len(_QA_CACHE) > QA_CACHE_MAX:
        _QA_CACHE.popitem(last=False)


# ─── 元数据过滤: 从问题规则抽取文档标题 ─────────────────
# 自查询 (self-query) 的轻量实现: 不走 LLM, 用规则从问题里抽取
# "《X》/ 标题包含X / 来自X的文档" 式的标题意图, 交给 search_multi
# 做标题子串过滤。抽取过严导致空结果时由调用方回退全库检索, 不会误拒答。
_TITLE_FILTER_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"《([^《》]{1,60}?)》"),                                               # 《标题》
    re.compile(r"标题(?:里|中|内)?(?:包含|含有|是|为|叫)[:：]?\s*['\"“']?([^，。？！,'\"”]{1,40}?)(?=的?(?:这篇|这个|该)?(?:文档|资料|文件)|[，。？！?吗呢]|\s|$)"),  # 标题包含X
    re.compile(r"(?:来自|出自)\s*['\"“']?([^，。？！'\"”]{1,40}?)(?=的?(?:文档|资料|文件))"),    # 来自X的文档
]


def _extract_title_filter(question: str) -> str:
    """从问题中规则抽取文档标题过滤词; 抽不到返回空串 (不过滤)"""
    for pat in _TITLE_FILTER_PATTERNS:
        m = pat.search(question or "")
        if m:
            t = (m.group(1) or "").strip().strip("《》'\"“”")
            if t:
                return t
    return ""


# ─── 数据结构 ──────────────────────────────────────────

@dataclass
class Citation:
    """答案引用的知识库片段"""
    index: int          # 证据编号 (1-based, 对应 prompt 里的 [1])
    doc_id: str
    doc_title: str
    chunk_index: int
    text: str
    score: float

    def to_api(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "docId": self.doc_id,
            "docTitle": self.doc_title,
            "chunkIndex": self.chunk_index,
            "text": self.text,
            "score": round(self.score, 4),
        }


@dataclass
class QAResult:
    """受控问答结果"""
    answer: str
    grounded: bool                      # True = 有知识库依据; False = 拒答
    reason: str                         # 判定说明 (拒答时指明卡在哪一层)
    citations: list[Citation] = field(default_factory=list)
    top_score: float = 0.0              # 检索最高分 (便于调阈值)
    gate: str = ""                      # 命中的门控: G1/G2/G3/G4/PASS
    elapsed_ms: float = 0.0             # 端到端耗时 (性能对比用)
    retrieval_ms: float = 0.0           # 检索阶段耗时
    llm_ms: float = 0.0                 # LLM 生成阶段耗时
    expand_ms: float = 0.0              # 查询扩展耗时
    hyde_ms: float = 0.0                # HyDE 假设性文档生成耗时
    query_variants: list[str] = field(default_factory=list)  # 检索变体 (不含原始问题)
    cached: bool = False                # 本次结果是否命中答案缓存

    def to_api(self) -> dict[str, Any]:
        return {
            "answer": self.answer,
            "grounded": self.grounded,
            "reason": self.reason,
            "source": "kb",
            "gate": self.gate,
            "topScore": round(self.top_score, 4),
            "citations": [c.to_api() for c in self.citations],
            "elapsedMs": round(self.elapsed_ms),
            "retrievalMs": round(self.retrieval_ms),
            "llmMs": round(self.llm_ms),
            "expandMs": round(self.expand_ms),
            "hydeMs": round(self.hyde_ms),
            "queryVariants": self.query_variants,
            "cached": self.cached,
        }


# ─── Prompt ────────────────────────────────────────────

SYSTEM_PROMPT = """你是一个严格受控的知识库问答助手。你唯一的信息来源是用户消息中给出的【知识库片段】。

铁律:
1. 只能使用【知识库片段】中的内容回答, 严禁使用你自己的任何先验知识、常识或推测。
2. 如果片段中没有直接回答问题的信息, 必须判定为无法回答, 不得拼凑、不得推断、不得"根据常识补充"。
3. 即使片段提到相关主题, 但没有正面回答用户所问的具体点, 也算无法回答。
4. 回答中每个事实性陈述都必须来自片段, 并在句末标注来源编号, 如 [1] 或 [1][2]。
5. 不要输出片段编号之外的引用, 不要编造片段编号。
6. 例外 — 宽泛/模糊问题: 用户问题宽泛、模糊或只是单个概念关键词 (如"基础设施"、"端口") 时,
   若片段对该概念之下的具体主题有直接、明确的描述 (如"新型基础设施"), 应就该具体主题作答,
   并在答案开头说明知识库覆盖的具体范围。这属于"能直接回答", 不要因问题不够具体而拒答。

输出格式: 必须是且仅是一个 JSON 对象, 不要包裹 markdown 代码块, 不要有任何额外文字。
{
  "grounded": true 或 false,
  "answer": "回答正文; grounded 为 false 时填空字符串",
  "used": [用到的片段编号, 整数数组; grounded 为 false 时填空数组]
}

判定 grounded 的标准: 片段中存在能直接支撑答案的明确内容。
仅仅"话题相关"不够, 必须是"问题能被片段直接回答"。
拿不准时一律 grounded=false。"""


# ─── 元问题直答: "有哪些文档" / "这个文档讲了什么" ──────────
# 这类问题问的是"库里有什么", 拿片段去检索必然空手而归, 白白走一遍门控后
# 回一句"不存在", 用户体感就是"没有回复"。直接在本地回答。

_META_DOC_LIST_RE = re.compile(
    r"(有哪些|有什么|都有哪些|多少个|列出|显示|查看|包含哪些).{0,8}(文档|资料|文件)"
    r"|(文档|资料)(清单|列表|目录)"
)

# "知识库里有什么？" —— 必须整句就问到这儿, 否则 "知识库里有哪些关于安全的文档"
# 这类正经问题会被误判成查清单
_META_KB_EMPTY_RE = re.compile(
    r"知识库(里|中|内)(都)?(有|存|包含|放了?)(什么|哪些|啥|多少)(文档|资料|文件|内容)?$"
)

# "知识库里有哪些关于安全的文档" 这类是要检索内容, 不是查清单
_META_DOC_LIST_NEG_RE = re.compile(r"关于|相关|涉及|提到|里面说|里说的|中说的")

_META_DOC_SUMMARY_RE = re.compile(
    r"(这个|这份|该|这篇|当前|本|这)文档.{0,6}(讲|说|写|关于|内容|什么|概述|简介|总结)"
    r"|文档(内容|概要|摘要|大意)"
    r"|(总结|概括|概述).{0,8}文档"
    r"|《[^》]{2,40}》.{0,8}(讲|说|写|内容|什么|概述|简介|总结|关于)"
)


def _match_doc_by_title(question: str, docs: list[Any]) -> Any | None:
    """问题里直接点名某个文档标题时返回该文档"""
    for d in docs:
        title = (getattr(d, "title", "") or "").strip()
        if len(title) < 4:
            continue
        for cut in (title, title[:8], title[:6]):
            if cut and cut in question:
                return d
    return None


def meta_doc_answer(question: str, namespace: str) -> QAResult | None:
    """知识库元信息直答 (文档清单 / 单文档开头内容)。

    不命中元问题意图或知识库为空时返回 None, 交给正常检索流程。
    """
    q = (question or "").strip()
    if not q:
        return None
    docs = kb_store.list_documents(namespace)
    if not docs:
        return None

    q_clean = q.rstrip("？?。.！!~ \t")
    is_list = (
        len(q_clean) <= 24
        and not _META_DOC_LIST_NEG_RE.search(q_clean)
        and bool(_META_DOC_LIST_RE.search(q_clean) or _META_KB_EMPTY_RE.search(q_clean))
    )
    if is_list:
        lines = [f"知识库中共有 {len(docs)} 个文档："]
        for i, d in enumerate(docs, 1):
            extra = []
            if getattr(d, "chunk_count", 0):
                extra.append(f"{d.chunk_count} 个片段")
            if getattr(d, "char_count", 0):
                extra.append(f"{d.char_count} 字")
            suffix = f"（{'，'.join(extra)}）" if extra else ""
            lines.append(f"{i}. 《{d.title}》{suffix}")
        lines.append("可以继续问我其中某份文档的具体内容。")
        return QAResult(
            answer="\n".join(lines), grounded=True,
            reason="知识库文档清单（直接回答）", gate="META", top_score=1.0,
        )

    if _META_DOC_SUMMARY_RE.search(q_clean):
        target = _match_doc_by_title(q, docs)
        if target is None and len(docs) == 1:
            target = docs[0]
        if target is None:
            titles = "、".join(f"《{d.title}》" for d in docs[:5])
            return QAResult(
                answer=f"知识库里有 {len(docs)} 个文档：{titles}。请指明想了解哪一份。",
                grounded=True, reason="文档选择（直接回答）", gate="META", top_score=1.0,
            )
        chunks = sorted(
            kb_store.get_document_chunks(namespace, target.doc_id),
            key=lambda c: c.chunk_index,
        )
        full = "\n".join((c.text or "").strip() for c in chunks)
        snippet = full[:600] + ("…" if len(full) > 600 else "")
        if not snippet:
            snippet = "（该文档暂无可用正文）"
        answer = (
            f"《{target.title}》共 {len(chunks)} 个片段、约 {target.char_count or len(full)} 字。"
            f"开头内容：\n\n{snippet}"
        )
        citations = []
        if chunks:
            citations.append(Citation(
                index=1, doc_id=target.doc_id, doc_title=target.title,
                chunk_index=chunks[0].chunk_index, text=snippet[:300], score=1.0,
            ))
        return QAResult(
            answer=answer, grounded=True, reason="文档开头内容（直接回答）",
            gate="META", top_score=1.0, citations=citations,
        )

    return None


def build_refusal_hints(namespace: str, question: str, max_docs: int = 5) -> dict[str, Any]:
    """拒答时给前端的可操作提示: 库里有啥、可以怎么问。"""
    docs = kb_store.list_documents(namespace)
    doc_items = [
        {"title": d.title, "chunks": getattr(d, "chunk_count", 0)}
        for d in docs[:max_docs]
    ]
    suggestions: list[str] = []
    if docs:
        suggestions.append("知识库里有哪些文档？")
        for d in docs[:3]:
            title = (d.title or "").strip()
            if title:
                suggestions.append(f"《{title[:18]}》讲了什么？")
    return {
        "emptyKb": len(docs) == 0,
        "documents": doc_items,
        "suggestions": suggestions[:4],
    }


def _build_evidence_block(results: list[Any]) -> str:
    """把检索结果拼成带编号的证据块"""
    parts: list[str] = []
    for i, r in enumerate(results, start=1):
        snippet = (r.chunk.text or "").strip()
        if len(snippet) > MAX_EVIDENCE_CHARS:
            snippet = snippet[:MAX_EVIDENCE_CHARS] + "…"
        title = r.doc_title or "未命名文档"
        parts.append(f"[{i}] 《{title}》 第{r.chunk.chunk_index + 1}段\n{snippet}")
    return "\n\n".join(parts)


def _extract_balanced_json_objects(text: str) -> list[dict[str, Any]]:
    """扫描文本中所有顶层平衡的 {...} 子串并解析为 dict (跳过字符串字面量内的花括号)"""
    objs: list[dict[str, Any]] = []
    stack: list[int] = []
    in_str = False
    escape = False
    for i, ch in enumerate(text):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            stack.append(i)
        elif ch == "}" and stack:
            start = stack.pop()
            if not stack:  # 顶层闭合 → 尝试解析
                try:
                    obj = json.loads(text[start:i + 1])
                    if isinstance(obj, dict):
                        objs.append(obj)
                except Exception:
                    pass
    return objs


def _parse_llm_json(raw: str) -> dict[str, Any] | None:
    """从 LLM 输出里稳健地抠出 JSON 对象

    兼容三类输出:
    1. 纯 JSON (理想情况)
    2. ```json 代码块包裹
    3. 推理模型 (如 Intern-S2 / deepseek-reasoner) 先输出长篇思考过程再给 JSON:
       逐个解析所有平衡 {...} 块, 从最后一个往前找 (末尾更可能是最终答案),
       优先返回含 "grounded" 键的对象 —— 思考文本里引用的示例 JSON 缺少该键,
       天然不会被误选
    """
    if not raw:
        return None
    text = raw.strip()
    # 去掉可能的 ```json 包裹
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    # 推理模型思考过程 + JSON: 从最后一个平衡块往前找
    candidates = _extract_balanced_json_objects(text)
    for obj in reversed(candidates):
        if "grounded" in obj:
            return obj
    return candidates[-1] if candidates else None


def _parse_variants(raw: str) -> list[str]:
    """从 LLM 输出里稳健地抠出 {"variants": [...]} 的字符串列表

    兼容: 纯 JSON / ```json 包裹 / 思考文本 + JSON (扫描平衡块)。
    """
    if not raw:
        return []
    text = raw.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)

    obj: dict[str, Any] | None = None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            obj = parsed
    except Exception:
        for cand in _extract_balanced_json_objects(text):
            if "variants" in cand:
                obj = cand
                break
    if obj is None:
        return []

    raw_list = obj.get("variants")
    if not isinstance(raw_list, list):
        return []
    out: list[str] = []
    for v in raw_list:
        if isinstance(v, str) and v.strip():
            out.append(v.strip())
    return out


async def _expand_query(question: str) -> tuple[list[str], float]:
    """LLM 查询扩展: 生成检索变体 (未启用/失败/超时时返回空列表, 走原始问题)。

    带变体缓存: 同一问题重复提问直接命中, 跳过整次 LLM 调用 (expand_ms 记 0)。
    """
    if not QUERY_EXPAND_ENABLED or EXPAND_VARIANTS <= 0:
        return [], 0.0
    if len(question) < MIN_EXPAND_QUESTION_CHARS:
        return [], 0.0

    # ── 变体缓存命中 ──
    cached = _EXPAND_CACHE.get(question)
    if cached is not None:
        ts, variants = cached
        if time.time() - ts <= EXPAND_CACHE_TTL:
            _EXPAND_CACHE.move_to_end(question)
            return list(variants), 0.0
        _EXPAND_CACHE.pop(question, None)

    t0 = time.perf_counter()
    try:
        resp = await chat_completion(
            messages=[{
                "role": "user",
                "content": f"{_EXPAND_PROMPT}\n\n【用户问题】\n{question}",
            }],
            temperature=0.3,      # 扩展需要一点发散, 但不能离题
            max_tokens=512,
            timeout=EXPAND_TIMEOUT,   # 扩展延迟波动大, 超时按失败处理 (回退无变体)
        )
        raw = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        print(f"[kb-qa] 查询扩展失败, 使用原始问题检索: {e}")
        return [], (time.perf_counter() - t0) * 1000
    expand_ms = (time.perf_counter() - t0) * 1000

    variants: list[str] = []
    seen = {question}
    for v in _parse_variants(raw):
        if v in seen:
            continue
        seen.add(v)
        variants.append(v)
        if len(variants) >= EXPAND_VARIANTS:
            break

    # 只缓存成功产出 (失败不缓存, 下次照常重试)
    if variants:
        _EXPAND_CACHE[question] = (time.time(), list(variants))
        _EXPAND_CACHE.move_to_end(question)
        while len(_EXPAND_CACHE) > EXPAND_CACHE_MAX:
            _EXPAND_CACHE.popitem(last=False)
        print(f"[kb-qa] 查询扩展: {question[:30]!r} → {variants}")
    return variants, expand_ms


async def _hyde_passage(question: str) -> tuple[str, float]:
    """HyDE: 生成假设性答案段落作为额外检索查询 (未启用/失败时返回空串)。"""
    if not HYDE_ENABLED:
        return "", 0.0
    t0 = time.perf_counter()
    try:
        resp = await chat_completion(
            messages=[{
                "role": "user",
                "content": f"{_HYDE_PROMPT}\n\n【问题】\n{question}",
            }],
            temperature=0.5,      # 假设性文档需要一点发散
            max_tokens=512,
        )
        passage = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        print(f"[kb-qa] HyDE 生成失败, 跳过: {e}")
        return "", (time.perf_counter() - t0) * 1000
    # 去掉推理模型可能输出的引号包裹与多余空白
    passage = passage.strip("\"\n")
    if passage:
        print(f"[kb-qa] HyDE: {question[:30]!r} → {passage[:50]!r}...")
    return passage, (time.perf_counter() - t0) * 1000


# ─── 核心问答 ──────────────────────────────────────────

async def answer_from_kb(
    session_id: str,
    question: str,
    top_k: int = RETRIEVAL_TOP_K,
) -> QAResult:
    """受控问答主入口 (带答案缓存)。

    严格只依据知识库回答; 证据不足则拒答。
    同一问题且库指纹 (文档级元数据哈希) 未变时直接返回缓存结果 (cached=True)。
    """
    question = (question or "").strip()
    if not question:
        return QAResult(
            answer=ABSTAIN_ANSWER, grounded=False,
            reason="问题为空", gate="G1",
        )

    namespace = get_kb_namespace(session_id)

    # ── 元问题直答: 问"库里有什么/这份文档讲什么"不该走检索门控 ──
    meta = meta_doc_answer(question, namespace)
    if meta is not None:
        return meta

    # ── 答案缓存: 库指纹 + 检索策略指纹双重验证, 上传/删除/改融合参数均自动失效 ──
    fingerprint = kb_store.get_fingerprint(namespace)
    cache_key = (namespace, question, top_k, search_strategy_tag())
    cached = _qa_cache_get(cache_key, fingerprint)
    if cached is not None:
        print(f"[kb-qa] 答案缓存命中: {question[:30]!r}")
        return replace(cached, cached=True)

    result = await _answer_from_kb_impl(session_id, question, top_k, namespace)
    _qa_cache_put(cache_key, fingerprint, result)
    return result


async def _answer_from_kb_impl(
    session_id: str,
    question: str,
    top_k: int,
    namespace: str,
) -> QAResult:
    """受控问答实际执行 (缓存未命中时调用)。"""
    t_start = time.perf_counter()

    # ── 查询扩展 (LLM 生成检索变体, 失败自动回退原始问题) ──
    query_variants, expand_ms = await _expand_query(question)
    queries = [question, *query_variants]

    # ── HyDE (假设性文档作为额外检索查询, 默认关闭) ──
    hyde_text, hyde_ms = await _hyde_passage(question)
    if hyde_text:
        queries.append(hyde_text)

    # ── 元数据过滤: 规则抽取标题意图 (《X》/标题包含X/来自X的文档) ──
    title_filter = _extract_title_filter(question)

    # ── 检索 (多查询融合: 每路独立召回, 同块取最大分) ──
    t_ret = time.perf_counter()
    try:
        results = await kb_store.search_multi(
            namespace, queries, limit=top_k, title_filter=title_filter,
        )
        if title_filter and not results:
            # 规则抽取可能过严 (如《X》是强调而非标题), 空结果回退全库检索, 不误拒答
            print(f"[kb-qa] 标题过滤 {title_filter!r} 无命中, 回退全库检索")
            results = await kb_store.search_multi(namespace, queries, limit=top_k)
    except Exception as e:
        return QAResult(
            answer=ABSTAIN_ANSWER, grounded=False,
            reason=f"检索失败: {e}", gate="G1",
            elapsed_ms=(time.perf_counter() - t_start) * 1000,
            expand_ms=expand_ms,
            query_variants=query_variants,
            retrieval_ms=(time.perf_counter() - t_ret) * 1000,
        )
    retrieval_ms = (time.perf_counter() - t_ret) * 1000
    llm_ms = 0.0

    def _finish(res: QAResult) -> QAResult:
        """统一补上耗时埋点 (性能对比用)"""
        res.elapsed_ms = (time.perf_counter() - t_start) * 1000
        res.retrieval_ms = retrieval_ms
        res.llm_ms = llm_ms
        res.expand_ms = expand_ms
        res.hyde_ms = hyde_ms
        res.query_variants = query_variants
        return res

    # ── G1: 无检索结果 ──
    if not results:
        return _finish(QAResult(
            answer=ABSTAIN_ANSWER, grounded=False,
            reason="知识库中未检索到任何相关内容", gate="G1",
        ))

    top_score = results[0].score

    # ── G2: 分数过低 (灰区以上才继续, 以下直接拒) ──
    if top_score < GRAY_ZONE_SCORE:
        return _finish(QAResult(
            answer=ABSTAIN_ANSWER, grounded=False,
            reason=f"检索相关度过低 (最高分 {top_score:.3f} < {GRAY_ZONE_SCORE})",
            top_score=top_score, gate="G2",
        ))

    # ── 调 LLM 判定 + 生成 ──
    evidence = _build_evidence_block(results)
    user_msg = (
        f"【知识库片段】\n{evidence}\n\n"
        f"【用户问题】\n{question}\n\n"
        f"请严格按系统要求判断片段是否能直接回答该问题, 并以 JSON 输出。"
    )

    t_llm = time.perf_counter()
    try:
        resp = await chat_completion(
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.0,      # 受控问答要确定性, 不要发散
            max_tokens=4096,      # 推理模型会先输出长思考过程, 1024 会把 JSON 截断
            timeout=QA_LLM_TIMEOUT,
        )
        raw = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        llm_ms = (time.perf_counter() - t_llm) * 1000
        msg = str(e)
        if "timeout" in msg.lower() or "timed out" in msg.lower():
            reason = f"模型响应超时（超过 {int(QA_LLM_TIMEOUT)} 秒），请重试或把问题问得更具体"
        else:
            reason = f"模型调用失败: {msg}"
        return _finish(QAResult(
            answer=ABSTAIN_ANSWER, grounded=False,
            reason=reason, top_score=top_score, gate="G3",
        ))
    finally:
        llm_ms = (time.perf_counter() - t_llm) * 1000

    parsed = _parse_llm_json(raw)

    # ── 解析失败: 保守拒答 (宁可不答, 不可乱答) ──
    if parsed is None:
        return _finish(QAResult(
            answer=ABSTAIN_ANSWER, grounded=False,
            reason="模型输出无法解析, 保守拒答", top_score=top_score, gate="G3",
        ))

    # ── G3: 模型自评证据不足 ──
    if not parsed.get("grounded"):
        return _finish(QAResult(
            answer=ABSTAIN_ANSWER, grounded=False,
            reason="模型判定知识库片段无法直接回答该问题",
            top_score=top_score, gate="G3",
        ))

    answer_text = str(parsed.get("answer") or "").strip()
    used_raw = parsed.get("used") or []

    # ── G4: 没有合法引用 → 视为幻觉 ──
    used: list[int] = []
    for u in used_raw if isinstance(used_raw, list) else []:
        try:
            idx = int(u)
        except Exception:
            continue
        if 1 <= idx <= len(results) and idx not in used:
            used.append(idx)

    if not answer_text or not used:
        return _finish(QAResult(
            answer=ABSTAIN_ANSWER, grounded=False,
            reason="模型给出的答案缺少合法片段引用, 判定为无依据",
            top_score=top_score, gate="G4",
        ))

    # ── 组装引用 (按 used 顺序, 上限 MAX_CITATIONS) ──
    citations: list[Citation] = []
    for idx in used[:MAX_CITATIONS]:
        r = results[idx - 1]
        snippet = (r.chunk.text or "").strip()
        citations.append(Citation(
            index=idx,
            doc_id=r.chunk.doc_id,
            doc_title=r.doc_title or "未命名文档",
            chunk_index=r.chunk.chunk_index,
            text=snippet[:300] + ("…" if len(snippet) > 300 else ""),
            score=r.score,
        ))

    return _finish(QAResult(
        answer=answer_text,
        grounded=True,
        reason="答案有知识库片段支撑",
        citations=citations,
        top_score=top_score,
        gate="PASS",
    ))
