"""知识库 API - 文档上传、预览、搜索、受控问答、统计、录入"""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from typing import Any
import os
import re

from knowledge_base import kb_store, get_kb_namespace

router = APIRouter(prefix="/api/kb", tags=["知识库"])


async def _fetch_url_text(url: str) -> str:
    """抓取 URL 并抽取纯文本 (PDF 走 pypdf, HTML 去标签), 供 upload/ingest 共用。"""
    import tempfile

    import httpx

    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")

    if url.lower().endswith(".pdf"):
        fd, tmp_path = tempfile.mkstemp(suffix=".pdf")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(resp.content)
            from pypdf import PdfReader

            reader = PdfReader(tmp_path)
            return "\n\n".join(page.extract_text() or "" for page in reader.pages)
        finally:
            os.remove(tmp_path)

    raw = resp.text
    raw = re.sub(r"<script[^>]*>[\s\S]*?</script>", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"<style[^>]*>[\s\S]*?</style>", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"<[^>]+>", "", raw)
    return re.sub(r"\s+", " ", raw).strip()


def _kb_extract_text_from_bytes(file_name: str, data: bytes) -> tuple[str, str, int]:
    """按扩展名从字节内容抽取纯文本。返回 (text, source_type, page_count)。"""
    import io

    lower = (file_name or "").lower()

    if lower.endswith(".pdf"):
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        pages = [p.extract_text() or "" for p in reader.pages]
        return "\n\n".join(pages), "pdf", len(reader.pages)

    if lower.endswith(".docx"):
        # docx 本质是 zip: 直接读 word/document.xml 去标签, 免装 python-docx
        import html as _html
        import zipfile
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            xml = zf.read("word/document.xml").decode("utf-8", errors="ignore")
        xml = re.sub(r"</w:p>", "\n", xml)
        xml = re.sub(r"<w:tab[^>]*/>", "\t", xml)
        xml = re.sub(r"<w:br[^>]*/>", "\n", xml)
        xml = re.sub(r"<w:t[^>]*>", "", xml)
        text = re.sub(r"<[^>]+>", "", xml)
        return _html.unescape(text).strip(), "docx", 1

    if lower.endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        lines: list[str] = []
        try:
            for ws in wb.worksheets:
                lines.append(f"# Sheet: {ws.title}")
                for row in ws.iter_rows(values_only=True):
                    cells = [str(c) for c in row if c is not None]
                    if cells:
                        lines.append("\t".join(cells))
            sheet_count = len(wb.worksheets)
        finally:
            try:
                wb.close()
            except Exception:
                pass
        return "\n".join(lines), "xlsx", sheet_count

    if lower.endswith((".html", ".htm")):
        raw = data.decode("utf-8", errors="ignore")
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(raw, "html.parser")
            for tag in soup(["script", "style"]):
                tag.decompose()
            return soup.get_text("\n").strip(), "html", 1
        except Exception:
            raw = re.sub(r"<script[^>]*>[\s\S]*?</script>", "", raw, flags=re.IGNORECASE)
            raw = re.sub(r"<style[^>]*>[\s\S]*?</style>", "", raw, flags=re.IGNORECASE)
            raw = re.sub(r"<[^>]+>", "", raw)
            return re.sub(r"\s+", " ", raw).strip(), "html", 1

    if lower.endswith(".md"):
        kind = "markdown"
    elif lower.endswith((".csv", ".json", ".log", ".txt", ".py", ".yaml", ".yml")):
        kind = "text"
    else:
        kind = "text"

    for enc in ("utf-8-sig", "utf-8", "gbk", "latin-1"):
        try:
            return data.decode(enc).strip(), kind, 1
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="ignore").strip(), kind, 1


@router.post("/upload")
async def kb_upload(request: Request):
    """上传文档到知识库"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    session_id = body.get("sessionId", "")
    if not session_id:
        return JSONResponse({"error": "sessionId 必填"}, status_code=400)

    namespace = get_kb_namespace(session_id)
    title = body.get("title", "未命名文档")
    source_type = "text"
    source_path = ""
    text = ""

    if body.get("text"):
        text = body["text"]
        source_type = "text"
    elif body.get("fileBase64"):
        # 浏览器真实加载本地文件 (FileReader → base64), 不依赖服务器本地路径
        import base64

        file_name = body.get("fileName", "upload.txt")
        raw_b64 = body["fileBase64"]
        if "," in raw_b64:
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            data = base64.b64decode(raw_b64)
        except Exception as e:
            return JSONResponse({"error": f"文件内容解码失败: {e}"}, status_code=400)
        try:
            text, source_type, _pages = _kb_extract_text_from_bytes(file_name, data)
        except Exception as e:
            return JSONResponse({"error": f"文件解析失败: {e}"}, status_code=500)
        source_path = file_name
    elif body.get("filePath"):
        file_path = body["filePath"]
        source_path = file_path
        if file_path.lower().endswith(".pdf"):
            source_type = "pdf"
            try:
                from pypdf import PdfReader
                reader = PdfReader(file_path)
                pages = []
                for page in reader.pages:
                    pages.append(page.extract_text() or "")
                text = "\n\n".join(pages)
            except Exception as e:
                return JSONResponse({"error": f"PDF 解析失败: {e}"}, status_code=500)
        else:
            source_type = "markdown"
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    text = f.read()
            except Exception as e:
                return JSONResponse({"error": f"文件读取失败: {e}"}, status_code=500)
    elif body.get("url"):
        url = body["url"]
        source_path = url
        source_type = "url"
        try:
            text = await _fetch_url_text(url)
        except Exception as e:
            return JSONResponse({"error": f"URL 抓取失败: {e}"}, status_code=500)
        if url.lower().endswith(".pdf"):
            source_type = "pdf"
    else:
        return JSONResponse({"error": "需要提供 text / filePath / url / fileBase64 之一"}, status_code=400)

    if not text or not text.strip():
        return JSONResponse({"error": "文档内容为空"}, status_code=400)

    max_chars = 100000
    if len(text) > max_chars:
        text = text[:max_chars]
        print(f"[knowledge-base] 文档超长，截断到 {max_chars} 字")

    try:
        doc = await kb_store.add_document(
            namespace=namespace,
            title=title,
            source_type=source_type,
            text=text,
            source_path=source_path,
        )
        return {"ok": True, "document": doc.to_api()}
    except Exception as e:
        return JSONResponse({"error": f"文档处理失败: {e}"}, status_code=500)


@router.post("/preview")
async def kb_preview(request: Request):
    """预览文档文字 (只解析不入库)

    请求体任选其一:
      {"text": "..."}
      {"filePath": "c:\\docs\\manual.pdf"}
      {"url": "https://example.com/doc.pdf"}
      {"fileName": "a.pdf", "fileBase64": "data:application/pdf;base64,..."}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    text = ""
    source_type = "text"
    page_count = 0

    try:
        if body.get("text"):
            text = body["text"]
            source_type = "text"
        elif body.get("fileBase64"):
            import base64
            file_name = body.get("fileName", "upload.txt")
            raw_b64 = body["fileBase64"]
            if "," in raw_b64:
                raw_b64 = raw_b64.split(",", 1)[1]
            data = base64.b64decode(raw_b64)
            text, source_type, page_count = _kb_extract_text_from_bytes(file_name, data)
        elif body.get("filePath"):
            file_path = body["filePath"]
            if not os.path.isfile(file_path):
                return JSONResponse({"error": f"文件不存在: {file_path}"}, status_code=400)
            with open(file_path, "rb") as f:
                data = f.read()
            text, source_type, page_count = _kb_extract_text_from_bytes(file_path, data)
        elif body.get("url"):
            import httpx
            url = body["url"]
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code != 200:
                return JSONResponse({"error": f"URL 请求失败: HTTP {resp.status_code}"}, status_code=500)
            name = url.split("?", 1)[0]
            text, source_type, page_count = _kb_extract_text_from_bytes(name, resp.content)
        else:
            return JSONResponse(
                {"error": "需要提供 text / filePath / url / fileBase64 之一"}, status_code=400
            )
    except Exception as e:
        return JSONResponse({"error": f"解析失败: {e}"}, status_code=500)

    if not text or not text.strip():
        return JSONResponse(
            {"error": "未提取到文字内容 (可能是扫描版图片文件, 需 OCR)"}, status_code=422
        )

    truncated = False
    if len(text) > 200000:
        text = text[:200000]
        truncated = True

    return {
        "ok": True,
        "sourceType": source_type,
        "pageCount": page_count,
        "charCount": len(text),
        "truncated": truncated,
        "text": text,
    }


@router.get("/documents")
async def kb_list_documents(session_id: str = ""):
    """列出知识库文档"""
    if session_id:
        namespace = get_kb_namespace(session_id)
        docs = kb_store.list_documents(namespace)
        return {
            "documents": [d.to_api() for d in docs],
            "count": len(docs),
        }
    else:
        all_docs = kb_store.list_all_documents()
        return {
            "documents": [
                {**doc.to_api(), "namespace": ns}
                for ns, doc in all_docs
            ],
            "count": len(all_docs),
        }


@router.get("/documents/{doc_id}/chunks")
async def kb_get_document_chunks(doc_id: str, session_id: str = ""):
    """获取文档的所有分块内容"""
    if session_id:
        namespace = get_kb_namespace(session_id)
        chunks = kb_store.get_document_chunks(namespace, doc_id)
    else:
        chunks = kb_store.get_document_chunks_cross_ns(doc_id)
    if not chunks:
        return JSONResponse({"error": "文档不存在或无内容"}, status_code=404)
    return {
        "docId": doc_id,
        "chunks": [
            {
                "chunkIndex": c.chunk_index,
                "text": c.text,
            }
            for c in chunks
        ],
        "count": len(chunks),
    }


@router.delete("/documents/{doc_id}")
async def kb_delete_document(doc_id: str, session_id: str = ""):
    """删除知识库文档及其所有分块"""
    if session_id:
        namespace = get_kb_namespace(session_id)
        deleted = kb_store.delete_document(namespace, doc_id)
    else:
        deleted = kb_store.delete_document_cross_ns(doc_id)
    return {"ok": deleted}


@router.post("/search")
async def kb_search(request: Request):
    """搜索知识库（调试用）"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    session_id = body.get("sessionId", "")
    query = body.get("query", "")
    if not session_id or not query:
        return JSONResponse({"error": "sessionId 和 query 必填"}, status_code=400)

    namespace = get_kb_namespace(session_id)
    results = await kb_store.search(namespace, query, limit=5)
    return {
        "results": [
            {
                "docId": r.chunk.doc_id,
                "docTitle": r.doc_title,
                "chunkIndex": r.chunk.chunk_index,
                "text": r.chunk.text[:300],
                "score": round(r.score, 4),
            }
            for r in results
        ],
        "count": len(results),
    }


@router.get("/stats")
async def kb_stats(session_id: str = ""):
    """知识库统计"""
    if not session_id:
        return JSONResponse({"error": "session_id 必填"}, status_code=400)
    namespace = get_kb_namespace(session_id)
    stats = kb_store.get_stats(namespace)
    return {"sessionId": session_id, **stats}


@router.post("/ingest")
async def kb_ingest(request: Request):
    """知识库录入接口 — 供外部系统/门户页调用"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    session_id = body.get("key", "") or body.get("sessionId", "")
    if not session_id:
        return JSONResponse({"error": "key (知识库密钥) 必填"}, status_code=400)

    title = body.get("title", "未命名文档")
    namespace = get_kb_namespace(session_id)

    if body.get("text"):
        text = body["text"]
        source_type = "text"
        source_path = ""
    elif body.get("url"):
        url = body["url"]
        source_path = url
        source_type = "url"
        try:
            text = await _fetch_url_text(url)
        except Exception as e:
            return JSONResponse({"error": f"URL 抓取失败: {e}"}, status_code=500)
        if url.lower().endswith(".pdf"):
            source_type = "pdf"
    else:
        return JSONResponse({"error": "需要提供 text 或 url"}, status_code=400)

    if not text or not text.strip():
        return JSONResponse({"error": "文档内容为空"}, status_code=400)

    max_chars = 100000
    if len(text) > max_chars:
        text = text[:max_chars]

    try:
        doc = await kb_store.add_document(
            namespace=namespace,
            title=title,
            source_type=source_type,
            text=text,
            source_path=source_path,
        )
        return {"ok": True, "document": doc.to_api()}
    except Exception as e:
        return JSONResponse({"error": f"录入失败: {e}"}, status_code=500)


@router.post("/ask")
async def kb_ask(request: Request):
    """知识库受控问答 — 只答知识库里有的, 没有就明确说不存在

    请求体:
      {"sessionId": "sess_xxx", "question": "...", "topK": 5, "mode": "kb" | "auto"}

    mode:
      kb   (默认) 纯知识库受控问答, 拒答即拒答
      auto 查询路由: 知识库优先, 四层门控拒答后自动转向 Web 搜索兜底
           (C-RAG 思想: 评估→改写/换源; Web 结果带 source="web" 标识, 不伪装成知识库)

    响应:
      {
        "answer": "...",
        "grounded": true/false,   # false = 拒答
        "source": "kb" | "web",   # 答案来源
        "reason": "判定说明",
        "gate": "G1/G2/G3/G4/PASS/WEB",
        "topScore": 0.42,
        "citations": [{index, docId, docTitle, chunkIndex, text, score}],
        "sources": [...]          # source=web 时: 网络来源 [{index, title, url, snippet, excerpt}]
      }
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    session_id = body.get("sessionId", "")
    question = body.get("question", "")
    if not session_id:
        return JSONResponse({"error": "sessionId 必填"}, status_code=400)
    # 清洗: 去掉私用区字符 (输入法组合残留, 如 U+E000) 与不可见控制符, 避免污染检索分词
    question = re.sub(
        r"[\ue000-\uf8ff\u200b-\u200f\ufeff\x00-\x08\x0b\x0c\x0e-\x1f]", "", question or ""
    ).strip()
    if not question:
        return JSONResponse({"error": "question 必填"}, status_code=400)

    try:
        top_k = int(body.get("topK", 5))
    except Exception:
        top_k = 5
    top_k = max(1, min(top_k, 20))

    mode = str(body.get("mode") or "kb").strip().lower()
    if mode not in ("kb", "auto"):
        mode = "kb"

    # 当前会话知识库为空时, 自动把其他会话的文档导入进来
    # (localStorage 清空/换浏览器会生成新 sessionId, 否则新会话提问全部拒答)
    namespace = get_kb_namespace(session_id)
    stats = kb_store.get_stats(namespace)
    if stats["chunks"] == 0:
        adopted, _skipped = await _adopt_foreign_docs(namespace)
        if adopted:
            print(
                f"[kb-ask] 当前会话知识库为空, 已自动导入 {adopted} 个其他会话文档 "
                f"(namespace={namespace[:24]}...)"
            )

    try:
        from kb_qa import answer_from_kb
        result = await answer_from_kb(session_id, question, top_k=top_k)
        print(
            f"[kb-ask] sess={session_id[:20]} q={question[:40]!r} mode={mode} "
            f"gate={result.gate} grounded={result.grounded} "
            f"variants={len(result.query_variants)} "
            f"elapsed={result.elapsed_ms:.0f}ms "
            f"(exp={result.expand_ms:.0f} ret={result.retrieval_ms:.0f} llm={result.llm_ms:.0f})"
        )

        # ── 查询路由: auto 模式下门控拒答 → Web 搜索兜底 ──
        if mode == "auto" and not result.grounded:
            return await _web_fallback_or_refuse(question, result)

        payload = result.to_api()
        # 拒答时带上"库里有什么/可以怎么问", 避免用户只看到一句"不存在"
        if not result.grounded:
            try:
                from kb_qa import build_refusal_hints
                payload["hints"] = build_refusal_hints(namespace, question)
            except Exception as e:
                print(f"[kb-ask] 生成提示失败(忽略): {e}")
        return payload
    except Exception as e:
        return JSONResponse({"error": f"问答失败: {e}"}, status_code=500)


async def _web_fallback_or_refuse(question: str, kb_result) -> Any:
    """auto 模式拒答后的 Web 兜底; 兜底失败则保留知识库拒答 (不把失败当"网上也没有")。"""
    from web_fallback import WEB_FALLBACK_ENABLED, answer_from_web

    if not WEB_FALLBACK_ENABLED:
        api = kb_result.to_api()
        api["webFallback"] = {"tried": False, "enabled": False}
        return api

    # 搜索候选: 关键词短语变体优先 (自然语言长句直接搜索命中率低), 原始问题兜底
    search_queries = [*reversed(kb_result.query_variants), question]
    web = await answer_from_web(question, search_queries=search_queries)
    if web.grounded:
        print(
            f"[kb-ask] web-fallback q={question[:40]!r} kbGate={kb_result.gate} → WEB "
            f"sources={len(web.sources)} elapsed={web.elapsed_ms:.0f}ms "
            f"(search={web.search_ms:.0f} fetch={web.fetch_ms:.0f} llm={web.llm_ms:.0f})"
        )
        api = web.to_api()
        api["source"] = "web"
        api["kbGate"] = kb_result.gate
        api["kbReason"] = kb_result.reason
        api["kbTopScore"] = round(kb_result.top_score, 4)
        api["elapsedMs"] = round(kb_result.elapsed_ms + web.elapsed_ms)
        return api

    # Web 兜底失败: 保留知识库拒答, 附带失败信息
    print(
        f"[kb-ask] web-fallback q={question[:40]!r} 失败: {web.error or web.reason}"
    )
    api = kb_result.to_api()
    api["webFallback"] = {
        "tried": True,
        "error": web.error,
        "reason": web.reason,
    }
    return api


# ─── LangChain + Chroma 备用 RAG 框架 ─────────────────────────


def _lc_guard() -> JSONResponse | None:
    """LangChain 未安装时返回明确错误, 而非让请求 500。"""
    try:
        import lc_rag
    except Exception as e:
        return JSONResponse(
            {"error": f"备用 RAG 框架加载失败: {e}"}, status_code=503
        )
    if not lc_rag.LC_AVAILABLE:
        return JSONResponse({"error": lc_rag._lc_unavailable()["error"]}, status_code=503)
    return None


async def _adopt_foreign_docs(target_ns: str) -> tuple[int, int]:
    """把其他会话知识库里的文档导入 target_ns (跨 namespace 复制, 按来源去重)

    供 /adopt 端点与 /ask 的空库自动导入共用。返回 (adopted, skipped)。
    """
    # 目标 namespace 已有文档 (按 source_path / title 去重)
    existing_docs = kb_store.list_documents(target_ns)
    existing_paths = {d.source_path for d in existing_docs if d.source_path}
    existing_titles = {d.title for d in existing_docs}

    # 全库扫描, 跳过目标 namespace 自身与测试用 namespace
    all_docs = kb_store.list_all_documents()
    adopted = 0
    skipped = 0
    for ns, doc in all_docs:
        if ns == target_ns:
            continue
        if "smoke" in ns.lower() or "test" in ns.lower():
            continue
        if doc.source_path and doc.source_path in existing_paths:
            skipped += 1
            continue
        if not doc.source_path and doc.title in existing_titles:
            skipped += 1
            continue
        chunks = kb_store.get_document_chunks(ns, doc.doc_id)
        text = "\n\n".join((c.text or "") for c in chunks)
        if not text.strip():
            continue
        try:
            await kb_store.add_document(
                namespace=target_ns,
                title=doc.title,
                source_type=doc.source_type,
                text=text,
                source_path=doc.source_path,
            )
        except Exception as e:
            print(f"[knowledge-base] 跨会话导入失败 {doc.doc_id}: {e}")
            continue
        adopted += 1
        if doc.source_path:
            existing_paths.add(doc.source_path)
        else:
            existing_titles.add(doc.title)

    print(
        f"[knowledge-base] 跨会话导入完成: 新增 {adopted} 个, 去重跳过 {skipped} 个 "
        f"(目标 namespace={target_ns[:24]}...)"
    )
    return adopted, skipped


@router.post("/adopt")
async def kb_adopt(request: Request):
    """把其他会话知识库里的文档导入当前会话 (跨 namespace 复制, 按来源去重)

    解决: 文档上传在会话 A、问答在会话 B 时, B 的知识库为空导致全部拒答。
    请求体: {"sessionId": "sess_xxx"}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    session_id = body.get("sessionId", "")
    if not session_id:
        return JSONResponse({"error": "sessionId 必填"}, status_code=400)

    adopted, skipped = await _adopt_foreign_docs(get_kb_namespace(session_id))
    return {"ok": True, "adopted": adopted, "skipped": skipped}


@router.post("/lc/ingest")
async def kb_lc_ingest(request: Request):
    """LangChain 备用框架文档入库

    请求体: {"sessionId": "sess_xxx", "title": "...", "text": "..."} 或 {"url": "..."}
    """
    guard = _lc_guard()
    if guard is not None:
        return guard

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    session_id = body.get("sessionId", "")
    if not session_id:
        return JSONResponse({"error": "sessionId 必填"}, status_code=400)
    title = body.get("title", "未命名文档")

    if body.get("text"):
        text = body["text"]
        source_type = "text"
    elif body.get("url"):
        url = body["url"]
        source_type = "url"
        try:
            text = await _fetch_url_text(url)
        except Exception as e:
            return JSONResponse({"error": f"URL 抓取失败: {e}"}, status_code=500)
        if url.lower().endswith(".pdf"):
            source_type = "pdf"
    else:
        return JSONResponse({"error": "需要提供 text 或 url"}, status_code=400)

    if not text or not text.strip():
        return JSONResponse({"error": "文档内容为空"}, status_code=400)
    if len(text) > 100000:
        text = text[:100000]

    import asyncio

    import lc_rag

    namespace = get_kb_namespace(session_id)
    try:
        info = await asyncio.to_thread(
            lc_rag.ingest, namespace, title, text, source_type
        )
        return {"ok": True, **info}
    except Exception as e:
        return JSONResponse({"error": f"入库失败: {e}"}, status_code=500)


@router.post("/lc/import")
async def kb_lc_import(request: Request):
    """从主框架导入该 session 的全部已有文档到 LangChain 备用索引 (一键激活)"""
    guard = _lc_guard()
    if guard is not None:
        return guard

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    session_id = body.get("sessionId", "")
    if not session_id:
        return JSONResponse({"error": "sessionId 必填"}, status_code=400)

    import asyncio

    import lc_rag

    namespace = get_kb_namespace(session_id)
    try:
        result = await asyncio.to_thread(lc_rag.import_from_primary, namespace)
        return {"ok": True, **result}
    except Exception as e:
        return JSONResponse({"error": f"导入失败: {e}"}, status_code=500)


@router.post("/lc/ask")
async def kb_lc_ask(request: Request):
    """LangChain 备用框架受控问答 — 与主框架 /ask 相同的拒答语义"""
    guard = _lc_guard()
    if guard is not None:
        return guard

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    session_id = body.get("sessionId", "")
    question = body.get("question", "")
    if not session_id:
        return JSONResponse({"error": "sessionId 必填"}, status_code=400)
    if not question or not question.strip():
        return JSONResponse({"error": "question 必填"}, status_code=400)

    try:
        top_k = int(body.get("topK", 5))
    except Exception:
        top_k = 5
    top_k = max(1, min(top_k, 20))

    import asyncio

    import lc_rag

    namespace = get_kb_namespace(session_id)
    try:
        # LC 索引为空时自动从主框架导入当前会话文档 (与 /ask 空库自动导入行为对齐,
        # 免去用户手动点"同步文档到 LangChain")
        st = await asyncio.to_thread(lc_rag.status, namespace)
        if st.get("chunks", 0) == 0:
            info = await asyncio.to_thread(lc_rag.import_from_primary, namespace)
            if info.get("chunks", 0) > 0:
                print(
                    f"[lc-ask] LC 索引为空, 已自动从主框架导入 "
                    f"{info.get('importedDocs', 0)} 个文档 ({info.get('chunks', 0)} 块)"
                )
        result = await asyncio.to_thread(lc_rag.ask, namespace, question, top_k)
        print(
            f"[lc-ask] sess={session_id[:20]} q={question[:40]!r} "
            f"gate={result.get('gate')} grounded={result.get('grounded')} "
            f"elapsed={result.get('elapsedMs')}ms"
        )
        return result
    except Exception as e:
        return JSONResponse({"error": f"问答失败: {e}"}, status_code=500)


@router.get("/lc/status")
async def kb_lc_status(session_id: str = ""):
    """LangChain 备用框架索引状态"""
    guard = _lc_guard()
    if guard is not None:
        return guard

    import asyncio

    import lc_rag

    if not session_id:
        return JSONResponse({"error": "session_id 必填"}, status_code=400)
    namespace = get_kb_namespace(session_id)
    try:
        return await asyncio.to_thread(lc_rag.status, namespace)
    except Exception as e:
        return JSONResponse({"error": f"状态查询失败: {e}"}, status_code=500)


@router.post("/compare")
async def kb_compare(request: Request):
    """双引擎性能对比 — 同一问题并发跑标准框架 + LangChain 备用框架

    请求体: {"sessionId": "sess_xxx", "question": "...", "topK": 5}
    响应: {
      "question": "...",
      "primary": {...主框架结果 (含 elapsedMs/retrievalMs/llmMs)},
      "langchain": {...LC 结果 (含 elapsedMs/retrievalMs/llmMs)},
      "faster": "primary" | "langchain" | "tie"
    }
    """
    guard = _lc_guard()
    if guard is not None:
        return guard

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    session_id = body.get("sessionId", "")
    question = body.get("question", "")
    if not session_id:
        return JSONResponse({"error": "sessionId 必填"}, status_code=400)
    if not question or not question.strip():
        return JSONResponse({"error": "question 必填"}, status_code=400)

    try:
        top_k = int(body.get("topK", 5))
    except Exception:
        top_k = 5
    top_k = max(1, min(top_k, 20))

    import asyncio

    import lc_rag
    from kb_qa import answer_from_kb

    namespace = get_kb_namespace(session_id)

    async def _run_primary() -> dict:
        try:
            result = await answer_from_kb(session_id, question, top_k=top_k)
            return result.to_api()
        except Exception as e:
            return {"error": f"主框架问答失败: {e}"}

    async def _run_langchain() -> dict:
        try:
            return await asyncio.to_thread(lc_rag.ask, namespace, question, top_k)
        except Exception as e:
            return {"error": f"LangChain 问答失败: {e}"}

    try:
        primary_api, lc_api = await asyncio.gather(
            _run_primary(), _run_langchain()
        )
    except Exception as e:
        return JSONResponse({"error": f"对比执行失败: {e}"}, status_code=500)

    p_ms = primary_api.get("elapsedMs")
    l_ms = lc_api.get("elapsedMs")
    if isinstance(p_ms, (int, float)) and isinstance(l_ms, (int, float)):
        diff = p_ms - l_ms
        faster = "primary" if diff < -20 else ("langchain" if diff > 20 else "tie")
    else:
        faster = ""

    return {
        "question": question,
        "primary": primary_api,
        "langchain": lc_api,
        "faster": faster,
    }


# ─── RAG 系统评估 (all-in-rag 第六章 "RAG 三元组") ─────────────


def _eval_guard() -> JSONResponse | None:
    """评估依赖 rag_eval (openai 客户端复用 deepseek 配置), 加载失败时明确报错。"""
    try:
        import rag_eval  # noqa: F401
        return None
    except Exception as e:
        return JSONResponse({"error": f"评估模块加载失败: {e}"}, status_code=503)


@router.post("/eval")
async def kb_eval(request: Request):
    """主框架 RAG 评估 — 对给定问题集跑 /ask 并做三元组评分

    请求体: {"sessionId": "sess_xxx", "questions": ["q1", "q2"], "topK": 5}
    响应: {
      "summary": {caseCount, avgContextRelevance, avgFaithfulness, avgAnswerRelevance, groundedRate},
      "results": [{question, answer, gate, grounded, contextRelevance, faithfulness, answerRelevance}]
    }
    """
    guard = _eval_guard()
    if guard is not None:
        return guard

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    session_id = body.get("sessionId", "")
    questions = body.get("questions") or []
    if not session_id:
        return JSONResponse({"error": "sessionId 必填"}, status_code=400)
    if not questions or not isinstance(questions, list):
        return JSONResponse({"error": "questions 必须为非空数组"}, status_code=400)

    try:
        top_k = int(body.get("topK", 5))
    except Exception:
        top_k = 5
    top_k = max(1, min(top_k, 20))

    import asyncio
    import rag_eval
    from kb_qa import answer_from_kb

    async def _run_one(q: str) -> dict:
        rag = (await answer_from_kb(session_id, q, top_k=top_k)).to_api()
        ctx = "\n\n".join(
            s.get("text", "") for s in (rag.get("citations") or rag.get("sources") or [])
        )
        triad = await asyncio.to_thread(
            rag_eval.evaluate_case, q, ctx, rag.get("answer", "")
        )
        return {
            **triad,
            "answer": (rag.get("answer") or "")[:300],
            "grounded": rag.get("grounded", False),
            "gate": rag.get("gate", ""),
            "elapsedMs": rag.get("elapsedMs", 0),
        }

    try:
        results = await asyncio.gather(*[_run_one(str(q)) for q in questions])
    except Exception as e:
        return JSONResponse({"error": f"评估执行失败: {e}"}, status_code=500)
    results = list(results)

    def _avg(key: str) -> float:
        vals = [r[key]["score"] for r in results if r[key]["score"] >= 0]
        return round(sum(vals) / len(vals), 2) if vals else -1

    summary = {
        "engine": "primary",
        "caseCount": len(results),
        "avgContextRelevance": _avg("contextRelevance"),
        "avgFaithfulness": _avg("faithfulness"),
        "avgAnswerRelevance": _avg("answerRelevance"),
        "groundedRate": (
            round(sum(1 for r in results if r["grounded"]) / len(results), 2)
            if results else 0
        ),
    }
    return {"summary": summary, "results": results}


@router.post("/lc/eval")
async def kb_lc_eval(request: Request):
    """LangChain 备用框架 RAG 评估 — 对给定问题集跑 /lc/ask 并做三元组评分

    请求体: {"sessionId": "sess_xxx", "questions": ["q1", "q2"], "topK": 5}
    """
    guard = _eval_guard()
    if guard is not None:
        return guard
    lc_guard = _lc_guard()
    if lc_guard is not None:
        return lc_guard

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "请求解析失败"}, status_code=400)

    session_id = body.get("sessionId", "")
    questions = body.get("questions") or []
    if not session_id:
        return JSONResponse({"error": "sessionId 必填"}, status_code=400)
    if not questions or not isinstance(questions, list):
        return JSONResponse({"error": "questions 必须为非空数组"}, status_code=400)

    try:
        top_k = int(body.get("topK", 5))
    except Exception:
        top_k = 5
    top_k = max(1, min(top_k, 20))

    import asyncio
    import lc_rag
    import rag_eval

    namespace = get_kb_namespace(session_id)

    async def _run_one(q: str) -> dict:
        rag = await asyncio.to_thread(lc_rag.ask, namespace, q, top_k)
        ctx = "\n\n".join(s.get("text", "") for s in rag.get("sources", []))
        triad = await asyncio.to_thread(
            rag_eval.evaluate_case, q, ctx, rag.get("answer", "")
        )
        return {
            **triad,
            "answer": (rag.get("answer") or "")[:300],
            "grounded": rag.get("grounded", False),
            "gate": rag.get("gate", ""),
            "elapsedMs": rag.get("elapsedMs", 0),
        }

    try:
        results = await asyncio.gather(*[_run_one(str(q)) for q in questions])
    except Exception as e:
        return JSONResponse({"error": f"评估执行失败: {e}"}, status_code=500)
    results = list(results)

    def _avg(key: str) -> float:
        vals = [r[key]["score"] for r in results if r[key]["score"] >= 0]
        return round(sum(vals) / len(vals), 2) if vals else -1

    summary = {
        "engine": "langchain-chroma",
        "caseCount": len(results),
        "avgContextRelevance": _avg("contextRelevance"),
        "avgFaithfulness": _avg("faithfulness"),
        "avgAnswerRelevance": _avg("answerRelevance"),
        "groundedRate": (
            round(sum(1 for r in results if r["grounded"]) / len(results), 2)
            if results else 0
        ),
    }
    return {"summary": summary, "results": results}
