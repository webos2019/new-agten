"""
KnowledgeBase — 知识库向量存储 + 文档分块 + 语义搜索

存储分工:
- Chroma (chroma_store.py): 分块文本 + 向量 (HNSW cosine ANN 检索), 落盘 data/chroma
- SQLite (sqlite_store.py): 文档元数据 (kb_documents) + namespace embedding 模型标识

隔离:
- namespace = kb:{session_id}
- 每个工作区（公司）有独立的知识库

设计要点:
- 文档分块: 按字符数滑窗切割 (chunk_size=500, overlap=50)
- 向量化: embedding.py 批量转向量 (hash 模式默认, 零 API key)
- 搜索: 混合检索 = Chroma 向量召回 (HNSW ANN) + BM25 关键词召回, 补足纯向量在中文场景的漏召,
        默认 RRF 名次融合 (RAG_FUSION_MODE=linear 可切回老的加权融合)
- 多查询融合: search_multi 支持原始问题 + 检索变体多路召回 (kb_qa 的 LLM 查询扩展),
        每路独立检索、同一分块取最大分, 分数尺度与单查询一致
- 近重复抑制: 已选证据块 token Jaccard >= RAG_NEAR_DUP_JACCARD (默认 0.8) 的候选跳过,
        保证送入 LLM 的证据多样性 (滑窗重叠容易产生高度相似块)
- 持久化: 内存缓存 + Write-Through (Chroma 向量 / SQLite 元数据)
- 降级: embedding 未配置时静默返回空结果
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from embedding import (
    embed_documents,
    embed_query,
    is_embedding_configured,
    get_embedding_model_id,
)
from dotenv import load_dotenv

from sqlite_store import SQLitePersistence
from chroma_store import ChromaKBStore

load_dotenv()


# ─── 常量 ──────────────────────────────────────────────

DEFAULT_CHUNK_SIZE = 500        # 每块最大字符数
DEFAULT_CHUNK_OVERLAP = 50      # 滑窗重叠字符数
MAX_SEARCH_RESULTS = 5          # 搜索返回上限
HYBRID_ALPHA = 0.65             # 混合检索: 向量分权重 (关键词权重 = 1 - alpha)
KEYWORD_CANDIDATE_SCORE = 0.30  # 关键词候选门槛 (补召回向量漏掉的强匹配块)
FUSED_THRESHOLD = 0.15          # 融合分最终门控 (加权融合天然低于单路分, 独立设定)
NEAR_DUP_JACCARD = float(os.getenv("RAG_NEAR_DUP_JACCARD", "0.8") or 0.8)  # 近重复抑制阈值
MAX_INJECT_RESULTS = 3          # 注入模型上下文的上限
MAX_INJECT_CHARS = 500          # 单条注入文本上限

# ─── 融合策略 ──────────────────────────────────────────
# rrf    : BM25 关键词召回 + 向量召回, 用 RRF 按排名融合 (默认)
# linear : 老行为, 关键词覆盖率 + 向量分按 HYBRID_ALPHA 线性加权
FUSION_MODE = (os.getenv("RAG_FUSION_MODE", "rrf") or "rrf").strip().lower()
RRF_K = int(os.getenv("RAG_RRF_K", "60") or 60)          # RRF 平滑常数 (原论文取 60)
BM25_K1 = float(os.getenv("RAG_BM25_K1", "1.5") or 1.5)  # 词频饱和参数
BM25_B = float(os.getenv("RAG_BM25_B", "0.75") or 0.75)  # 文档长度归一化强度

# 中文虚词: 双字组以它们结尾时丢该组 (跨词产物), 详见 _token_list
_ZH_STOP_SUFFIX = frozenset("的了着过是在和与及等有为对把被从到给让使得都还要会可就而并或之其这那吗呢吧啊")


# ─── 数据结构 ──────────────────────────────────────────

@dataclass
class KnowledgeChunk:
    """文档分块"""
    chunk_id: str
    doc_id: str
    chunk_index: int
    text: str
    embedding: list[float] | None = None
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "chunk_index": self.chunk_index,
            "text": self.text,
            "embedding": self.embedding,
            "created_at": self.created_at,
        }


@dataclass
class KnowledgeDocument:
    """文档元数据"""
    doc_id: str
    title: str
    source_type: str        # text / pdf / markdown / url
    source_path: str
    chunk_count: int = 0
    char_count: int = 0
    created_at: float = field(default_factory=time.time)

    def to_dto(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "title": self.title,
            "source_type": self.source_type,
            "source_path": self.source_path,
            "chunk_count": self.chunk_count,
            "char_count": self.char_count,
            "created_at": self.created_at,
        }

    def to_api(self) -> dict[str, Any]:
        """前端 API 格式 (camelCase)"""
        return {
            "docId": self.doc_id,
            "title": self.title,
            "sourceType": self.source_type,
            "sourcePath": self.source_path,
            "chunkCount": self.chunk_count,
            "charCount": self.char_count,
            "createdAt": self.created_at,
        }


@dataclass
class KnowledgeSearchResult:
    """搜索结果"""
    chunk: KnowledgeChunk
    score: float
    doc_title: str = ""


class KnowledgeBaseStore:
    """
    知识库存储 — 服务端单例。

    - 按 namespace（kb:{session_id}）隔离
    - 文档分块后批量向量化
    - 向量搜索: Chroma HNSW cosine ANN (score = 1 - distance)
    - 关键词召回: 内存 token 缓存, 中英分词重合度
    - 持久化: 内存缓存 + Write-Through (Chroma 向量 / SQLite 元数据)
    - 服务重启后自动从持久层恢复
    """

    def __init__(
        self,
        persistence: SQLitePersistence | None = None,
        chroma: ChromaKBStore | None = None,
    ):
        # namespace -> { chunk_id -> KnowledgeChunk }
        self._namespaces: dict[str, dict[str, KnowledgeChunk]] = {}
        # namespace -> { doc_id -> KnowledgeDocument }
        self._docs: dict[str, dict[str, KnowledgeDocument]] = {}
        self._persistence = persistence
        self._chroma = chroma
        self._loaded_namespaces: set[str] = set()
        # namespace -> 入库时使用的 embedding 模型标识 (模型切换 → 自动重嵌入迁移)
        self._ns_embedding_model: dict[str, str | None] = {}
        # chunk_id -> 关键词 token 集合 (混合检索用, 分块文本不变可安全复用)
        self._token_cache: dict[str, set[str]] = {}
        # chunk_id -> 词频 / token 长度 (BM25 统计, 同上可复用)
        self._tf_cache: dict[str, Counter] = {}
        self._dl_cache: dict[str, int] = {}
        # namespace -> ((分块数, 总字符数), df 表, N, avgdl)
        self._bm25_cache: dict[str, tuple[tuple[int, int], Counter, int, float]] = {}

    # ─── Namespace 模型标识追踪 ────────────────────────

    def _get_namespace_model_id(self, namespace: str) -> str:
        """读取 namespace 入库时的 embedding 模型标识 ('' = 未知/旧数据)"""
        mid = self._ns_embedding_model.get(namespace)
        if mid is not None:
            return mid
        stored = ""
        if self._persistence and self._persistence.is_enabled:
            stored = self._persistence.get_kb_namespace_meta(namespace)
        self._ns_embedding_model[namespace] = stored
        return stored

    def _set_namespace_model_id(self, namespace: str, model_id: str) -> None:
        """记录 namespace 当前使用的 embedding 模型标识"""
        self._ns_embedding_model[namespace] = model_id
        if self._persistence and self._persistence.is_enabled:
            self._persistence.save_kb_namespace_meta(namespace, model_id)

    async def _ensure_namespace_embeddings(self, namespace: str) -> None:
        """
        模型漂移迁移: namespace 元数据里的模型 != 当前模型 → 用存储的 chunk 原文
        整体重嵌入 (Chroma 里存有原文, 无需重新上传文档), 并更新元数据。

        - embedding 未配置: 跳过 (等配置后再迁移)
        - 重嵌入失败: 保留旧元数据, 下次检索重试
        - 维度变更 (hash 512 → api 1024): 新向量写入新维度 collection,
          迁移成功后删除旧维度记录
        """
        if not is_embedding_configured():
            return
        current = get_embedding_model_id()
        stored = self._get_namespace_model_id(namespace)
        if stored == current:
            return

        ns = self._get_chunks_namespace(namespace)
        targets = [c for c in ns.values() if c.text]
        if not targets:
            self._set_namespace_model_id(namespace, current)
            return

        print(
            f"[knowledge-base] embedding 模型变更 ({stored or '未知'} → {current}), "
            f"开始重嵌入 {len(targets)} 个分块 (namespace={namespace[:20]}...)"
        )
        try:
            vectors = await embed_documents([c.text for c in targets])
        except Exception as e:
            print(f"[knowledge-base] 重嵌入失败 (下次检索重试): {e}")
            return

        for chunk, vec in zip(targets, vectors):
            chunk.embedding = vec

        # 落盘: 先清旧维度记录, 再整体写入当前模型维度
        if self._chroma and self._chroma.is_enabled:
            self._chroma.delete_chunks(namespace)
            self._chroma.save_chunks(namespace, [c.to_dict() for c in targets])

        self._set_namespace_model_id(namespace, current)
        print(f"[knowledge-base] 重嵌入完成: {len(targets)} 个分块已迁移到 {current}")

    # ─── 内存缓存 (惰性 DB 恢复) ───────────────────────

    def _get_chunks_namespace(self, namespace: str) -> dict[str, KnowledgeChunk]:
        if namespace not in self._namespaces:
            self._namespaces[namespace] = {}
            self._load_namespace_from_db(namespace)
        return self._namespaces[namespace]

    def _get_docs_namespace(self, namespace: str) -> dict[str, KnowledgeDocument]:
        if namespace not in self._docs:
            self._docs[namespace] = {}
            # 文档元数据同样惰性从 SQLite 恢复 (与 chunks 一致, 幂等)
            self._load_namespace_from_db(namespace)
        return self._docs[namespace]

    def _load_namespace_from_db(self, namespace: str) -> None:
        """从 Chroma + SQLite 加载 namespace 下的所有分块和文档"""
        if namespace in self._loaded_namespaces:
            return
        self._loaded_namespaces.add(namespace)

        try:
            # 加载分块 (Chroma, 含向量)
            chunk_list: list[dict[str, Any]] = []
            if self._chroma and self._chroma.is_enabled:
                chunk_list = self._chroma.load_chunks(namespace)
            ns = self._namespaces.setdefault(namespace, {})
            for stored in chunk_list:
                chunk = KnowledgeChunk(
                    chunk_id=stored["chunk_id"],
                    doc_id=stored["doc_id"],
                    chunk_index=stored["chunk_index"],
                    text=stored["text"],
                    embedding=stored.get("embedding"),
                    created_at=stored.get("created_at", time.time()),
                )
                ns[chunk.chunk_id] = chunk

            # 加载文档元数据 (SQLite)
            doc_list: list[dict[str, Any]] = []
            if self._persistence and self._persistence.is_enabled:
                doc_list = self._persistence.load_kb_documents(namespace)
            docs = self._docs.setdefault(namespace, {})
            for d in doc_list:
                doc = KnowledgeDocument(
                    doc_id=d["doc_id"],
                    title=d["title"],
                    source_type=d["source_type"],
                    source_path=d["source_path"],
                    chunk_count=d["chunk_count"],
                    char_count=d["char_count"],
                    created_at=d["created_at"],
                )
                docs[doc.doc_id] = doc

            if chunk_list or doc_list:
                print(f"[knowledge-base] 从持久层恢复 {len(doc_list)} 个文档, "
                      f"{len(chunk_list)} 个分块 (namespace={namespace[:20]}...)")
        except Exception as e:
            print(f"[knowledge-base] 从持久层恢复失败: {e}")

    # ─── 关键词检索 (混合召回用) ──────────────────────

    @staticmethod
    def _token_list(text: str, include_single: bool = True) -> list[str]:
        """
        中英混合分词 (保留重复, 供 BM25 统计词频): 中文单字 + 双字组, 英文/数字按词 (长度≥2)。

        include_single=False 时只出词组 (双字组 + 英文词): BM25 用这套。
        单字在中文里几乎处处命中 ("公""司""年"), 会让 BM25 给无关问题打出虚高分。

        双字组若以虚词结尾则丢弃 ("制造的" → 会切出 "造的" 这种跨词片段,
        它的 df 很小、idf 反而很高, 会让 BM25 打出虚假高分)。
        只砍后缀不砍前缀: "中国""上市" 这类真词必须留着。
        """
        if not text:
            return []
        toks: list[str] = []
        for word in re.findall(r"[a-zA-Z0-9_]+", text.lower()):
            if len(word) >= 2:
                toks.append(word)
        for seg in re.findall(r"[\u4e00-\u9fff]+", text):
            for i, ch in enumerate(seg):
                if include_single:
                    toks.append(ch)
                if i + 1 < len(seg) and seg[i + 1] not in _ZH_STOP_SUFFIX:
                    toks.append(seg[i:i + 2])
        return toks

    @staticmethod
    def _bm25_tokens(text: str) -> list[str]:
        """BM25 专用分词: 只要词组, 不要单字"""
        return KnowledgeBaseStore._token_list(text, include_single=False)

    @staticmethod
    def _tokenize(text: str) -> set[str]:
        """去重后的 token 集合 (覆盖率打分 / 近重复判定用)"""
        return set(KnowledgeBaseStore._token_list(text))

    @staticmethod
    def _keyword_score(query_tokens: set[str], text_tokens: set[str]) -> float:
        """关键词重合度 (0~1): 以 query 覆盖率为主, 文本覆盖率轻微惩罚超长噪声块。"""
        if not query_tokens or not text_tokens:
            return 0.0
        inter = len(query_tokens & text_tokens)
        if inter == 0:
            return 0.0
        q_cov = inter / len(query_tokens)
        t_cov = inter / len(text_tokens)
        return 0.85 * q_cov + 0.15 * t_cov

    def _chunk_tokens(self, chunk: KnowledgeChunk) -> set[str]:
        """获取分块的关键词 token (惰性缓存)"""
        toks = self._token_cache.get(chunk.chunk_id)
        if toks is None:
            toks = self._tokenize(chunk.text)
            self._token_cache[chunk.chunk_id] = toks
        return toks

    # ─── BM25 关键词召回 (RRF 融合的两路之一) ────────────

    def _chunk_tf(self, chunk: KnowledgeChunk) -> Counter:
        """分块词频 (含重复, 惰性缓存)"""
        tf = self._tf_cache.get(chunk.chunk_id)
        if tf is None:
            tf = Counter(self._bm25_tokens(chunk.text or ""))
            self._tf_cache[chunk.chunk_id] = tf
        return tf

    def _chunk_len(self, chunk: KnowledgeChunk) -> int:
        """分块 token 长度 (BM25 的 dl, 惰性缓存)"""
        dl = self._dl_cache.get(chunk.chunk_id)
        if dl is None:
            dl = sum(self._chunk_tf(chunk).values())
            self._dl_cache[chunk.chunk_id] = dl
        return dl

    def _bm25_stats(
        self, namespace: str, ns: dict[str, KnowledgeChunk]
    ) -> tuple[Counter, int, float]:
        """
        namespace 级 BM25 统计: (df 表, 文档数 N, 平均长度 avgdl)。

        用 (分块数, 总字符数) 做失效判断: 上传/删除文档会让缓存自动重建,
        不必在每个写入口手动打脏标记。
        """
        key = (len(ns), sum(len(c.text or "") for c in ns.values()))
        cached = self._bm25_cache.get(namespace)
        if cached and cached[0] == key:
            return cached[1], cached[2], cached[3]

        df: Counter = Counter()
        total_len = 0
        for chunk in ns.values():
            df.update(self._chunk_tf(chunk).keys())
            total_len += self._chunk_len(chunk)
        n_docs = len(ns)
        avgdl = (total_len / n_docs) if n_docs else 0.0
        self._bm25_cache[namespace] = (key, df, n_docs, avgdl)
        return df, n_docs, avgdl

    def _bm25_query_scores(
        self, namespace: str, ns: dict[str, KnowledgeChunk], queries: list[str]
    ) -> dict[str, float]:
        """
        多查询 BM25 召回: 每个查询独立打分, 同一分块取最大分。

        idf = ln(1 + (N - df + 0.5) / (df + 0.5))  # 平滑, 恒正
        score = Σ idf * tf*(k1+1) / (tf + k1*(1 - b + b*dl/avgdl))
        """
        df, n_docs, avgdl = self._bm25_stats(namespace, ns)
        if not n_docs or avgdl <= 0:
            return {}

        scores: dict[str, float] = {}
        for q in queries:
            q_tokens = set(self._bm25_tokens(q))
            if not q_tokens:
                continue
            # 只有出现在库里的查询词才需要算 idf, 其余 tf=0 直接跳过
            weighted = {t: df[t] for t in q_tokens if df.get(t, 0) > 0}
            if not weighted:
                continue
            for cid, chunk in ns.items():
                tf = self._chunk_tf(chunk)
                dl = self._chunk_len(chunk)
                if dl <= 0:
                    continue
                score = 0.0
                for token, dfi in weighted.items():
                    f = tf.get(token, 0)
                    if not f:
                        continue
                    idf = math.log(1.0 + (n_docs - dfi + 0.5) / (dfi + 0.5))
                    score += idf * (f * (BM25_K1 + 1.0)) / (
                        f + BM25_K1 * (1.0 - BM25_B + BM25_B * dl / avgdl)
                    )
                if score > scores.get(cid, 0.0):
                    scores[cid] = score
        return scores

    @staticmethod
    def _split_sentences(text: str) -> list[str]:
        """按中英文句末标点和换行切句, 标点保留在前一句末尾。"""
        if not text:
            return []
        parts = re.split(r"(?<=[。！？；!?;\n])", text)
        return [p for p in parts if p]

    # ─── 文档分块 ─────────────────────────────────────

    @staticmethod
    def chunk_text(
        text: str,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        overlap: int = DEFAULT_CHUNK_OVERLAP,
    ) -> list[str]:
        """
        文本分块: 按字符数滑窗切割。

        - 尽量在句子边界（句号、换行）处切割
        - 滑窗重叠保证上下文连续性
        """
        if not text or not text.strip():
            return []

        overlap = max(0, min(overlap, chunk_size // 2))
        chunks: list[str] = []
        current = ""

        # 段落 → 句子逐级下探, 尽量在句子边界收口
        for para in text.split("\n\n"):
            units = KnowledgeBaseStore._split_sentences(para) or [para]
            for unit in units:
                # 单句仍超长: 先收口当前块, 再对该句硬切 (带重叠)
                if len(unit) > chunk_size:
                    if current:
                        chunks.append(current.strip())
                        current = ""
                    start = 0
                    while start < len(unit):
                        end = start + chunk_size
                        chunks.append(unit[start:end].strip())
                        if end >= len(unit):
                            break
                        start = end - overlap
                    continue

                if not current:
                    current = unit
                elif len(current) + len(unit) <= chunk_size:
                    current += unit
                else:
                    chunks.append(current.strip())
                    # 重叠: 从上一块末尾截取, 保持上下文连续
                    tail = current[-overlap:] if overlap else ""
                    current = (tail + unit).strip() if tail else unit

        if current.strip():
            chunks.append(current.strip())

        result = [c for c in chunks if c]
        return result if result else [text[:chunk_size]]

    # ─── 添加文档 ─────────────────────────────────────

    async def add_document(
        self,
        namespace: str,
        title: str,
        source_type: str,
        text: str,
        source_path: str = "",
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        overlap: int = DEFAULT_CHUNK_OVERLAP,
    ) -> KnowledgeDocument:
        """
        添加文档: 分块 → 向量化 → 存储。

        返回: KnowledgeDocument 元数据
        """
        if not text or not text.strip():
            raise ValueError("文档内容不能为空")

        # 1. 分块
        chunks_text = self.chunk_text(text, chunk_size, overlap)
        if not chunks_text:
            raise ValueError("分块后无有效内容")

        # 2. 检查 embedding 是否可用; 先做模型漂移迁移 (旧分块 → 当前模型), 再入新块
        if not is_embedding_configured():
            # embedding 未配置: 只存文本，不向量化
            embeddings: list[list[float] | None] = [None] * len(chunks_text)
            print(f"[knowledge-base] embedding 未配置，仅存储文本 (chunks={len(chunks_text)})")
        else:
            await self._ensure_namespace_embeddings(namespace)
            # 3. 批量向量化
            try:
                embeddings = await embed_documents(chunks_text)
            except Exception as e:
                # 向量化失败: 降级为仅存储文本（仍可后续搜索时用关键词匹配）
                print(f"[knowledge-base] 向量化失败，降级为仅存储文本: {e}")
                embeddings = [None] * len(chunks_text)

        # 4. 生成文档元数据
        doc_id = f"doc_{uuid.uuid4().hex[:12]}"
        total_chars = len(text)
        doc = KnowledgeDocument(
            doc_id=doc_id,
            title=title or "未命名文档",
            source_type=source_type,
            source_path=source_path,
            chunk_count=len(chunks_text),
            char_count=total_chars,
        )

        # 5. 存储分块 (内存 + Chroma 批量落盘)
        ns = self._get_chunks_namespace(namespace)
        docs = self._get_docs_namespace(namespace)

        new_chunks: list[KnowledgeChunk] = []
        for i, (chunk_text_val, emb) in enumerate(zip(chunks_text, embeddings)):
            chunk_id = f"chunk_{doc_id}_{i}"
            chunk = KnowledgeChunk(
                chunk_id=chunk_id,
                doc_id=doc_id,
                chunk_index=i,
                text=chunk_text_val,
                embedding=emb,
            )
            ns[chunk_id] = chunk
            new_chunks.append(chunk)

        if self._chroma and self._chroma.is_enabled:
            # 无向量的降级分块不落盘 (Chroma 必须带向量), 仅内存保留
            self._chroma.save_chunks(namespace, [c.to_dict() for c in new_chunks])

        # 6. 存储文档元数据 (内存 + SQLite)
        docs[doc_id] = doc
        if self._persistence and self._persistence.is_enabled:
            self._persistence.save_kb_document(namespace, doc.to_dto())

        print(f"[knowledge-base] 文档已添加: '{doc.title}' ({len(chunks_text)} 块, "
              f"{total_chars} 字, namespace={namespace[:20]}...)")
        # 新块全部带向量时才记录当前模型 (有降级块时保持旧元数据, 让下次检索重试迁移)
        if is_embedding_configured() and embeddings and all(embeddings):
            self._set_namespace_model_id(namespace, get_embedding_model_id())
        return doc

    # ─── 语义搜索 ─────────────────────────────────────

    async def search(
        self,
        namespace: str,
        query: str,
        limit: int = MAX_SEARCH_RESULTS,
    ) -> list[KnowledgeSearchResult]:
        """单查询混合检索 (兼容入口, 详见 search_multi)。"""
        return await self.search_multi(namespace, [query], limit)

    async def search_multi(
        self,
        namespace: str,
        queries: list[str],
        limit: int = MAX_SEARCH_RESULTS,
        title_filter: str = "",
    ) -> list[KnowledgeSearchResult]:
        """
        多查询混合语义搜索: 向量召回 + 关键词召回加权融合。

        - queries: [原始问题, 变体1, ...] (kb_qa 的 LLM 查询扩展产出)
        - title_filter: 文档标题子串过滤 (自查询元数据过滤的轻量实现,
          规则抽取见 kb_qa._extract_title_filter); 匹配不到任何文档时返回空,
          由调用方决定是否回退全库检索
        - 向量召回: 每个查询独立 Chroma HNSW ANN, 同一分块取各查询最大分
        - 关键词召回: rrf 模式用 BM25 (idf + 词频饱和 + 长度归一化), 每查询独立打分取最大分;
          linear 模式用关键词覆盖率
        - 融合: rrf 模式按两路名次做 RRF (1/(k+rank)) 排序, 但对外 score 仍是
          HYBRID_ALPHA 加权混合分, 保证 G2 门控阈值尺度不变;
          linear 模式维持老行为 (加权分既是排序分也是门控分)
        - 近重复抑制: 与已选块 token Jaccard >= NEAR_DUP_JACCARD 的候选跳过,
          保证证据多样性; 检索结果不足 limit 时继续向下补齐
        - embedding 不可用或失败时自动降级为纯关键词检索
        """
        qs: list[str] = []
        seen: set[str] = set()
        for q in queries or []:
            q = (q or "").strip()
            if q and q not in seen:
                seen.add(q)
                qs.append(q)
        if not qs:
            return []

        ns = self._get_chunks_namespace(namespace)
        if not ns:
            return []

        docs = self._get_docs_namespace(namespace)

        # ── 元数据过滤: 标题子串匹配的文档才进入候选 ──
        allowed_doc_ids: set[str] | None = None
        if title_filter:
            tf = title_filter.strip().lower()
            allowed_doc_ids = {
                d.doc_id for d in docs.values()
                if tf in (d.title or "").lower()
            }
        vector_scores: dict[str, float] = {}

        # ── 路线 1: 向量召回 (每查询独立 ANN, 同块取最大分) ──
        if is_embedding_configured():
            # 模型漂移检测: embedding 模型变更 → 先迁移旧分块再检索
            await self._ensure_namespace_embeddings(namespace)
            for q in qs:
                try:
                    query_embedding = await embed_query(q)
                except Exception as e:
                    print(f"[knowledge-base] embed_query 失败, 降级为纯关键词检索: {e}")
                    continue
                if query_embedding is None:
                    continue
                if not (self._chroma and self._chroma.is_enabled):
                    continue
                # 候选池放宽, 给融合排序留余量
                pool = max(limit * 4, 20)
                for hit in self._chroma.query(namespace, query_embedding, pool):
                    cid = hit["chunk_id"]
                    score = hit["score"]
                    if score > vector_scores.get(cid, 0.0):
                        vector_scores[cid] = score

        # ── 路线 2: 关键词召回 ──
        # rrf 模式: BM25 (idf + 词频饱和 + 长度归一化), 原始分按批次最高分归一化到 0~1
        # linear 模式: 老行为, 关键词覆盖率打分
        keyword_scores: dict[str, float] = {}
        if FUSION_MODE == "rrf":
            bm25_raw = self._bm25_query_scores(namespace, ns, qs)
            max_bm25 = max(bm25_raw.values()) if bm25_raw else 0.0
            if max_bm25 > 0:
                keyword_scores = {cid: s / max_bm25 for cid, s in bm25_raw.items()}
        else:
            for q in qs:
                query_tokens = self._tokenize(q)
                if not query_tokens:
                    continue
                for chunk in ns.values():
                    if not chunk.text:
                        continue
                    ks = self._keyword_score(query_tokens, self._chunk_tokens(chunk))
                    if ks < KEYWORD_CANDIDATE_SCORE:
                        continue
                    if ks > keyword_scores.get(chunk.chunk_id, 0.0):
                        keyword_scores[chunk.chunk_id] = ks

        # ── 融合排序 ──
        # 分数有两个用途, 必须分开:
        #   gate 分: 与单路同尺度 (0~1) 的可解释混合分 → 决定过不过 FUSED_THRESHOLD,
        #            kb_qa 的 G2 门控阈值语义因此保持不变
        #   sort 分: rrf 模式用 RRF 名次融合 (1/(k+rank)), 只决定排序;
        #            linear 模式直接拿 gate 分排序 (老行为)
        rrf_scores: dict[str, float] = {}
        if FUSION_MODE == "rrf":
            for rank, (cid, _s) in enumerate(
                sorted(vector_scores.items(), key=lambda kv: kv[1], reverse=True), start=1
            ):
                rrf_scores[cid] = rrf_scores.get(cid, 0.0) + 1.0 / (RRF_K + rank)
            for rank, (cid, _s) in enumerate(
                sorted(keyword_scores.items(), key=lambda kv: kv[1], reverse=True), start=1
            ):
                rrf_scores[cid] = rrf_scores.get(cid, 0.0) + 1.0 / (RRF_K + rank)

        # 按 namespace 插入顺序遍历候选: 同分时顺序稳定可复现 (set 遍历顺序随机)
        candidate_ids = set(vector_scores) | set(keyword_scores)
        fused: list[tuple[KnowledgeChunk, float, float]] = []
        for cid, chunk in ns.items():
            if cid not in candidate_ids:
                continue
            if allowed_doc_ids is not None and chunk.doc_id not in allowed_doc_ids:
                continue
            gate_score = (
                HYBRID_ALPHA * vector_scores.get(cid, 0.0)
                + (1.0 - HYBRID_ALPHA) * keyword_scores.get(cid, 0.0)
            )
            if gate_score < FUSED_THRESHOLD:
                continue
            sort_score = rrf_scores.get(cid, 0.0) if rrf_scores else gate_score
            fused.append((chunk, gate_score, sort_score))

        fused.sort(key=lambda item: (-item[2], -item[1]))
        ranked: list[tuple[KnowledgeChunk, float]] = [(c, g) for c, g, _ in fused]

        # ── 近重复抑制 (证据多样性) + 补齐 ──
        selected: list[tuple[KnowledgeChunk, float]] = []
        selected_tokens: list[set[str]] = []
        for chunk, score in ranked:
            if len(selected) >= limit:
                break
            toks = self._chunk_tokens(chunk)
            if toks:
                is_dup = False
                for st in selected_tokens:
                    union = len(toks | st)
                    if union and len(toks & st) / union >= NEAR_DUP_JACCARD:
                        is_dup = True
                        break
                if is_dup:
                    continue
            selected.append((chunk, score))
            selected_tokens.append(toks)

        # RRF 排序与 gate 分不同源, 会出现"后一名分数反而更高"的倒挂;
        # 对外 score 做前缀最小化 (只影响展示与日志, 首条即 top_score, 门控不变)
        results: list[KnowledgeSearchResult] = []
        prev = float("inf")
        for chunk, score in selected:
            shown = min(score, prev)
            prev = shown
            doc = docs.get(chunk.doc_id)
            results.append(KnowledgeSearchResult(
                chunk=chunk,
                score=shown,
                doc_title=doc.title if doc else "",
            ))
        return results

    # ─── 列出文档 ─────────────────────────────────────

    def list_documents(self, namespace: str) -> list[KnowledgeDocument]:
        """列出 namespace 下所有文档"""
        docs = self._get_docs_namespace(namespace)
        return sorted(docs.values(), key=lambda d: d.created_at, reverse=True)

    def list_all_documents(self) -> list[tuple[str, KnowledgeDocument]]:
        """列出所有 namespace 下的所有文档

        返回: [(namespace, document), ...] 按 created_at 降序
        用于知识库管理页面跨工作区展示全部文档。
        """
        result: list[tuple[str, KnowledgeDocument]] = []
        # 触发所有 namespace 从 DB 加载
        if self._persistence and self._persistence.is_enabled:
            all_ns = self._persistence.list_kb_namespaces()
            for ns in all_ns:
                self._get_chunks_namespace(ns)  # 触发加载
                self._get_docs_namespace(ns)
        for ns, docs in self._docs.items():
            for doc in docs.values():
                result.append((ns, doc))
        result.sort(key=lambda x: x[1].created_at, reverse=True)
        return result

    # ─── 获取文档分块内容 ─────────────────────────────

    def get_document_chunks(self, namespace: str, doc_id: str) -> list[KnowledgeChunk]:
        """获取指定文档的所有分块（按 chunk_index 排序）"""
        ns = self._get_chunks_namespace(namespace)
        chunks = [c for c in ns.values() if c.doc_id == doc_id]
        chunks.sort(key=lambda c: c.chunk_index)
        return chunks

    def get_document_chunks_cross_ns(self, doc_id: str) -> list[KnowledgeChunk]:
        """跨 namespace 获取文档分块（用于管理页面按 doc_id 查看）"""
        # 先从 SQLite 查找 doc_id 所在的 namespace
        if self._persistence and self._persistence.is_enabled:
            ns = self._persistence.find_kb_namespace_by_doc(doc_id)
            if ns:
                return self.get_document_chunks(ns, doc_id)
        # 降级: 遍历内存中所有 namespace
        for ns in self._namespaces:
            chunks = self.get_document_chunks(ns, doc_id)
            if chunks:
                return chunks
        return []

    def delete_document_cross_ns(self, doc_id: str) -> bool:
        """跨 namespace 删除文档"""
        # 先从 SQLite 查找 doc_id 所在的 namespace
        if self._persistence and self._persistence.is_enabled:
            ns = self._persistence.find_kb_namespace_by_doc(doc_id)
            if ns:
                return self.delete_document(ns, doc_id)
        # 降级: 遍历内存
        for ns in list(self._docs.keys()):
            if self.delete_document(ns, doc_id):
                return True
        return False

    # ─── 删除文档 ─────────────────────────────────────

    def delete_document(self, namespace: str, doc_id: str) -> bool:
        """删除文档及其所有分块"""
        ns = self._get_chunks_namespace(namespace)
        docs = self._get_docs_namespace(namespace)

        if doc_id not in docs:
            return False

        # 删除分块
        to_remove = [cid for cid, chunk in ns.items() if chunk.doc_id == doc_id]
        for cid in to_remove:
            del ns[cid]
            self._token_cache.pop(cid, None)
            self._tf_cache.pop(cid, None)
            self._dl_cache.pop(cid, None)
        if to_remove:
            self._bm25_cache.pop(namespace, None)

        # 删除文档元数据
        del docs[doc_id]

        # 持久化删除
        if self._chroma and self._chroma.is_enabled:
            self._chroma.delete_chunks(namespace, doc_id)
        if self._persistence and self._persistence.is_enabled:
            self._persistence.delete_kb_document(namespace, doc_id)

        print(f"[knowledge-base] 文档已删除: {doc_id} (namespace={namespace[:20]}...)")
        return True

    # ─── 统计 ─────────────────────────────────────────

    def get_stats(self, namespace: str) -> dict[str, int]:
        """获取知识库统计"""
        ns = self._get_chunks_namespace(namespace)
        docs = self._get_docs_namespace(namespace)
        return {
            "documents": len(docs),
            "chunks": len(ns),
        }

    def get_fingerprint(self, namespace: str) -> str:
        """知识库内容指纹 (答案缓存用)。

        取文档级元数据摘要 (doc_id + 分块数 + 字数 + 创建时间), 排序后哈希:
        - 新增/删除文档 → doc_id 集合变化, 指纹变化
        - 同量替换 (删一篇 3 块再传一篇 3 块, 计数完全不变) → doc_id 变化, 指纹同样变化
          (旧实现只取 (文档数, 分块数), 这种情况会误命中过期答案)
        - 仅遍历文档 (O(#docs)), 不扫分块, 缓存命中路径开销可忽略

        注意: 此指纹只是"库变了没"的快速判定, 不做内容级校验。
        """
        docs = self._get_docs_namespace(namespace)
        parts = sorted(
            f"{d.doc_id}|{d.chunk_count}|{d.char_count}|{round(d.created_at, 3)}"
            for d in docs.values()
        )
        raw = "\x1f".join(parts)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()


# ─── 全局单例 ──────────────────────────────────────────

from sqlite_store import get_persistence
from chroma_store import get_chroma_store

kb_store = KnowledgeBaseStore(
    persistence=get_persistence(),
    chroma=get_chroma_store(),
)


def search_strategy_tag() -> str:
    """
    检索策略指纹。

    放进答案缓存 key: 改融合模式 / RRF k / BM25 参数后, 旧缓存自动失效,
    不会出现"改了检索逻辑但答案还是老的"。
    """
    if FUSION_MODE == "rrf":
        # v2: BM25 只对词组 (双字组/英文词) 计分, 排除单字假匹配
        return f"rrf-v2-k{RRF_K}-k1{BM25_K1}-b{BM25_B}"
    return f"linear-a{HYBRID_ALPHA}"


# ─── Namespace 工具 ────────────────────────────────────

def get_kb_namespace(session_id: str) -> str:
    """
    根据 session_id 生成知识库 namespace。

    结构: kb:{session_id}
    """
    return f"kb:{session_id}"
