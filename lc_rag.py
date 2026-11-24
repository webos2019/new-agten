"""
LC-RAG — LangChain + Chroma 备用 RAG 框架

与主框架 (knowledge_base.py + kb_qa.py) 并行存在的第二套 RAG 链路, 互不干扰:
- 主框架: 手写混合检索 + 四层门控, Chroma 存 data/chroma
- 备用框架: LangChain LCEL 组件化链路, Chroma 存 data/chroma_lc (独立目录)

架构:
  入库: RecursiveCharacterTextSplitter 中文感知分块 → PyEmbeddingAdapter
        (复用 embedding.py, 当前 hash 512 维) → langchain_chroma.Chroma upsert
  问答: Chroma similarity_search_with_score (HNSW cosine) 取宽候选池
        → 关键词重合度加权融合 (与主框架同款混合检索, hash 向量语义弱时的关键补召回)
        → 融合分门控 + 近重复抑制 (token Jaccard, 防重复导入/滑窗重叠淹没证据)
        → 复用 kb_qa 的受控问答 Prompt + JSON 解析 (含 grounded/used 门控)
        → ChatOpenAI (商汤 SenseTime, OpenAI 兼容) 生成带引用答案

接口 (routers/kb.py):
  POST /api/kb/lc/ingest   直接入库
  POST /api/kb/lc/import   从主框架导入已有文档 (一键激活备用引擎)
  POST /api/kb/lc/ask      受控问答
  GET  /api/kb/lc/status   索引状态

配置 (.env):
  LC_CHROMA_PATH=data/chroma_lc     备用索引落盘目录
  LC_MIN_SCORE=0.15                 融合分门控 (fused = 0.65*向量 + 0.35*关键词)
  LC_TOP_K=5                        送入 LLM 的证据条数上限

依赖: pip install langchain langchain-chroma langchain-openai
LangChain 未安装时 LC_AVAILABLE=False, 路由返回明确错误而非崩溃。
"""

from __future__ import annotations

import os
import re
import uuid
from typing import Any

from dotenv import load_dotenv

load_dotenv()

LC_CHROMA_PATH = os.getenv("LC_CHROMA_PATH", "data/chroma_lc")
LC_MIN_SCORE = float(os.getenv("LC_MIN_SCORE", "0.15") or 0.15)
LC_TOP_K = int(os.getenv("LC_TOP_K", "5") or 5)
LC_HYBRID_ALPHA = 0.65          # 混合检索: 向量分权重 (关键词权重 = 1 - alpha)
LC_NEAR_DUP_JACCARD = 0.8       # 近重复抑制: token Jaccard 阈值
LC_CHUNK_SIZE = 500
LC_CHUNK_OVERLAP = 50
LC_MAX_EVIDENCE_CHARS = 800
LC_MAX_CITATIONS = 3

try:
    from langchain_chroma import Chroma
    from langchain_core.embeddings import Embeddings
    from langchain_openai import ChatOpenAI
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    LC_AVAILABLE = True
    LC_IMPORT_ERROR = ""
except ImportError as e:
    LC_AVAILABLE = False
    LC_IMPORT_ERROR = str(e)

from deepseek import API_KEY as LLM_API_KEY, API_BASE as LLM_API_BASE, MODEL as LLM_MODEL
from embedding import EFFECTIVE_MODE
from kb_qa import SYSTEM_PROMPT as QA_SYSTEM_PROMPT, _parse_llm_json, ABSTAIN_ANSWER

ENGINE_NAME = "langchain-chroma"


def _lc_unavailable() -> dict[str, Any]:
    return {
        "engine": ENGINE_NAME,
        "available": False,
        "error": f"LangChain 未安装或导入失败: {LC_IMPORT_ERROR}。"
        "请运行: pip install langchain langchain-chroma langchain-openai",
    }


# ─── Embedding 适配 (embedding.py → LangChain Embeddings) ───


def _sync_embed(texts: list[str]) -> list[list[float]]:
    """同步向量化 (hash/local 模式原生同步; api 模式为异步实现, 备用框架暂不支持)"""
    if EFFECTIVE_MODE == "hash":
        from embedding import _hash_encode

        return _hash_encode(list(texts))
    if EFFECTIVE_MODE == "local":
        from embedding import _local_encode

        return _local_encode(list(texts))
    raise RuntimeError(
        f"LC-RAG 备用框架暂不支持 EMBEDDING_MODE=api (当前: {EFFECTIVE_MODE}), "
        "请使用 hash 或 local 模式"
    )


class PyEmbeddingAdapter(Embeddings):
    """把 embedding.py 的向量化能力适配为 LangChain Embeddings 接口"""

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return _sync_embed(texts)

    def embed_query(self, text: str) -> list[float]:
        return _sync_embed([text])[0]


# ─── 组件工厂 ──────────────────────────────────────────


def _sanitize_collection(namespace: str) -> str:
    """namespace → 合法 Chroma collection 名 (字母数字开头, 3-63 字符)"""
    name = re.sub(r"[^a-zA-Z0-9_-]", "_", namespace)
    return f"lc_{name}"[:63]


def _get_splitter() -> RecursiveCharacterTextSplitter:
    """中文感知递归分块器 (与主框架 chunk_size/overlap 对齐)"""
    return RecursiveCharacterTextSplitter(
        chunk_size=LC_CHUNK_SIZE,
        chunk_overlap=LC_CHUNK_OVERLAP,
        separators=["\n\n", "\n", "。", "！", "？", "；", "，", " ", ""],
    )


def _get_store(namespace: str) -> Chroma:
    """获取 namespace 对应的 LangChain Chroma 向量库 (每个工作区独立 collection)"""
    return Chroma(
        collection_name=_sanitize_collection(namespace),
        persist_directory=LC_CHROMA_PATH,
        embedding_function=PyEmbeddingAdapter(),
        collection_metadata={"hnsw:space": "cosine"},
    )


def _get_llm() -> ChatOpenAI:
    """备用框架 LLM — 复用主框架的商汤 SenseTime 配置"""
    return ChatOpenAI(
        model=LLM_MODEL,
        api_key=LLM_API_KEY,
        base_url=LLM_API_BASE,
        temperature=0.0,
        max_tokens=4096,  # 推理模型会先输出长思考过程, 1024 会把 JSON 截断
    )


def _store_count(store: Chroma) -> int:
    """获取 collection 内分块数 (兼容不同 langchain_chroma 版本的属性名)"""
    try:
        col = getattr(store, "collection", None) or getattr(store, "_collection", None)
        if col is not None:
            return int(col.count())
    except Exception:
        pass
    try:
        return len((store.get() or {}).get("ids", []))
    except Exception:
        return 0


# ─── 混合检索 (与主框架同款: 向量 + 关键词加权融合) ───
# hash 向量是字符 n-gram, 无语义泛化: "奖金" 块与 "智能体比赛奖金" 的向量分
# 可能低于满篇 "智能体" 的噪声块而漏召回; 关键词重合度补足这一路。

def _tokenize(text: str) -> set[str]:
    """中英混合分词 (复用主框架逻辑: 中文单字+双字组, 英文按词)"""
    from knowledge_base import KnowledgeBaseStore

    return KnowledgeBaseStore._tokenize(text)


def _keyword_score(query_tokens: set[str], text_tokens: set[str]) -> float:
    """关键词重合度 (复用主框架逻辑)"""
    from knowledge_base import KnowledgeBaseStore

    return KnowledgeBaseStore._keyword_score(query_tokens, text_tokens)


def _retrieve(store: Chroma, question: str, top_k: int) -> list[dict[str, Any]]:
    """混合检索: Chroma ANN 宽候选池 → 向量/关键词加权融合 → 门控 → 近重复抑制

    返回 [{"doc", "vec", "kw", "score"(融合分)}], 按融合分降序, 截取 top_k。
    """
    pairs = store.similarity_search_with_score(question, k=max(top_k * 4, 20))
    q_tokens = _tokenize(question)

    scored: list[dict[str, Any]] = []
    for doc, dist in pairs:
        vec_score = 1.0 - float(dist)
        kw_score = _keyword_score(q_tokens, _tokenize(doc.page_content or ""))
        fused = LC_HYBRID_ALPHA * vec_score + (1.0 - LC_HYBRID_ALPHA) * kw_score
        if fused >= LC_MIN_SCORE:
            scored.append({
                "doc": doc,
                "vec": vec_score,
                "kw": kw_score,
                "score": fused,
            })

    scored.sort(key=lambda s: s["score"], reverse=True)

    # 近重复抑制: 重复导入/滑窗重叠产生的高度相似块只保留一条
    selected: list[dict[str, Any]] = []
    selected_tokens: list[set[str]] = []
    for s in scored:
        if len(selected) >= top_k:
            break
        toks = _tokenize(s["doc"].page_content or "")
        if toks:
            is_dup = False
            for st in selected_tokens:
                union = len(toks | st)
                if union and len(toks & st) / union >= LC_NEAR_DUP_JACCARD:
                    is_dup = True
                    break
            if is_dup:
                continue
        selected.append(s)
        selected_tokens.append(toks)
    return selected


# ─── 入库 ──────────────────────────────────────────────


def ingest(
    namespace: str,
    title: str,
    text: str,
    source_type: str = "text",
) -> dict[str, Any]:
    """文档入库: 中文感知分块 → 向量化 → Chroma upsert"""
    if not text or not text.strip():
        raise ValueError("文档内容不能为空")

    doc_id = f"lcdoc_{uuid.uuid4().hex[:12]}"
    splitter = _get_splitter()
    pieces = splitter.split_text(text)
    if not pieces:
        raise ValueError("分块后无有效内容")

    metas: list[dict[str, Any]] = [
        {
            "doc_id": doc_id,
            "title": title or "未命名文档",
            "chunk_index": i,
            "source_type": source_type,
            "namespace": namespace,
        }
        for i in range(len(pieces))
    ]
    ids = [f"{doc_id}_{i}" for i in range(len(pieces))]

    store = _get_store(namespace)
    store.add_texts(pieces, metadatas=metas, ids=ids)

    print(
        f"[lc-rag] 文档已入库: '{title}' ({len(pieces)} 块, "
        f"{len(text)} 字, namespace={namespace[:20]}...)"
    )
    return {
        "docId": doc_id,
        "title": title or "未命名文档",
        "chunkCount": len(pieces),
        "charCount": len(text),
    }


def import_from_primary(namespace: str) -> dict[str, Any]:
    """从主框架 (knowledge_base.py) 导入该 namespace 的全部已有文档

    用途: 主框架已有文档一键激活备用引擎, 无需重新上传。
    """
    from knowledge_base import kb_store

    docs = kb_store.list_documents(namespace)
    imported_docs = 0
    total_chunks = 0
    for doc in docs:
        pieces = kb_store.get_document_chunks(namespace, doc.doc_id)
        if not pieces:
            continue
        text = "\n\n".join((p.text or "") for p in pieces)
        if not text.strip():
            continue
        info = ingest(namespace, doc.title, text, doc.source_type)
        imported_docs += 1
        total_chunks += info["chunkCount"]

    print(
        f"[lc-rag] 主框架文档导入完成: {imported_docs} 个文档, "
        f"{total_chunks} 块 (namespace={namespace[:20]}...)"
    )
    return {
        "namespace": namespace,
        "importedDocs": imported_docs,
        "chunks": total_chunks,
    }


# ─── 受控问答 ──────────────────────────────────────────


def ask(namespace: str, question: str, top_k: int = LC_TOP_K) -> dict[str, Any]:
    """受控问答: 检索 → 分数门控 → LLM 生成带引用答案

    与主框架 kb_qa.answer_from_kb 同一受控约束 (只答库内内容),
    复用其 SYSTEM_PROMPT 与 JSON 解析, 拒答语义一致。
    返回带耗时埋点 (elapsedMs/retrievalMs/llmMs), 供性能对比。
    """
    import time

    t_start = time.perf_counter()
    retrieval_ms = 0.0
    llm_ms = 0.0

    base = {"engine": ENGINE_NAME, "available": True}

    def _finish(result: dict[str, Any], gate: str) -> dict[str, Any]:
        result["gate"] = gate
        result["elapsedMs"] = round((time.perf_counter() - t_start) * 1000)
        result["retrievalMs"] = round(retrieval_ms)
        result["llmMs"] = round(llm_ms)
        return result

    def _abstain(reason: str, gate: str) -> dict[str, Any]:
        return _finish(
            {
                **base,
                "answer": ABSTAIN_ANSWER,
                "grounded": False,
                "reason": reason,
                "sources": [],
            },
            gate,
        )

    question = (question or "").strip()
    if not question:
        return _abstain("问题为空", "G1")

    # ── 检索 (混合: ANN 宽候选 → 向量+关键词融合 → 门控 → 去重) ──
    t_ret = time.perf_counter()
    try:
        store = _get_store(namespace)
        scored = _retrieve(store, question, top_k)
    except Exception as e:
        retrieval_ms = (time.perf_counter() - t_ret) * 1000
        return _abstain(f"LangChain 检索失败: {e}", "G1")
    retrieval_ms = (time.perf_counter() - t_ret) * 1000

    if not scored:
        return _abstain(
            f"LangChain 检索无相关内容 (融合分门控 {LC_MIN_SCORE})", "G1"
        )

    # ── 证据拼装 (与主框架 kb_qa 格式一致) ──
    evidence_parts: list[str] = []
    for i, s in enumerate(scored, start=1):
        meta = s["doc"].metadata or {}
        snippet = (s["doc"].page_content or "").strip()
        if len(snippet) > LC_MAX_EVIDENCE_CHARS:
            snippet = snippet[:LC_MAX_EVIDENCE_CHARS] + "…"
        evidence_parts.append(
            f"[{i}] 《{meta.get('title', '未命名文档')}》 第{int(meta.get('chunk_index', 0)) + 1}段\n{snippet}"
        )
    evidence = "\n\n".join(evidence_parts)

    user_msg = (
        f"【知识库片段】\n{evidence}\n\n"
        f"【用户问题】\n{question}\n\n"
        f"请严格按系统要求判断片段是否能直接回答该问题, 并以 JSON 输出。"
    )

    t_llm = time.perf_counter()
    try:
        llm = _get_llm()
        resp = llm.invoke(
            [
                {"role": "system", "content": QA_SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ]
        )
        raw = (resp.content or "").strip()
    except Exception as e:
        llm_ms = (time.perf_counter() - t_llm) * 1000
        return _abstain(f"模型调用失败: {e}", "G3")
    llm_ms = (time.perf_counter() - t_llm) * 1000

    parsed = _parse_llm_json(raw)

    if parsed is None:
        return _abstain("模型输出无法解析, 保守拒答", "G3")

    if not parsed.get("grounded"):
        return _abstain("模型判定知识库片段无法直接回答该问题", "G3")

    answer_text = str(parsed.get("answer") or "").strip()
    used_raw = parsed.get("used") or []

    used: list[int] = []
    if isinstance(used_raw, list):
        for u in used_raw:
            try:
                idx = int(u)
            except Exception:
                continue
            if 1 <= idx <= len(scored) and idx not in used:
                used.append(idx)

    if not answer_text or not used:
        return _abstain("模型给出的答案缺少合法片段引用, 判定为无依据", "G4")

    top_score = scored[0]["score"]
    sources: list[dict[str, Any]] = []
    for idx in used[:LC_MAX_CITATIONS]:
        s = scored[idx - 1]
        meta = s["doc"].metadata or {}
        snippet = (s["doc"].page_content or "").strip()
        sources.append(
            {
                "index": idx,
                "docId": meta.get("doc_id", ""),
                "docTitle": meta.get("title", "未命名文档"),
                "chunkIndex": int(meta.get("chunk_index", 0)),
                "text": snippet[:300] + ("…" if len(snippet) > 300 else ""),
                "score": round(s["score"], 4),
            }
        )

    return _finish(
        {
            **base,
            "answer": answer_text,
            "grounded": True,
            "reason": "答案有知识库片段支撑",
            "topScore": round(top_score, 4),
            "sources": sources,
        },
        "PASS",
    )


# ─── 状态 ──────────────────────────────────────────────


def status(namespace: str) -> dict[str, Any]:
    """备用引擎索引状态"""
    store = _get_store(namespace)
    return {
        "engine": ENGINE_NAME,
        "available": True,
        "namespace": namespace,
        "collection": _sanitize_collection(namespace),
        "path": LC_CHROMA_PATH,
        "chunks": _store_count(store),
        "minScore": LC_MIN_SCORE,
        "hybridAlpha": LC_HYBRID_ALPHA,
        "topK": LC_TOP_K,
        "embeddingMode": EFFECTIVE_MODE,
        "llmModel": LLM_MODEL,
    }
