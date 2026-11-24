"""
RAG 检索优化测试套件

覆盖:
  1. 单元测试 — _parse_variants 查询扩展输出解析 (纯函数, 7 项)
  2. 单元测试 — search_multi 多查询融合 (不同问法命中不同分块)
  3. 单元测试 — 近重复抑制 (高度相似证据块只保留一条)
  4. 单元测试 — chunk_text 分块基本行为回归
  5. 单元测试 — Web 回退: Bing/DDG 结果解析 + 跳转链解码 + WebAnswerResult 序列化
  6. 单元测试 — HyDE 开关门控 (RAG_HYDE 默认关闭)
  7. API 端到端 — /api/kb/search / /api/kb/ask (含 expandMs / queryVariants / source 字段)
  8. API 端到端 — /api/kb/ask mode=auto 查询路由 (KB 优先 → Web 兜底, 需外网)

运行方式:
  python test_rag.py            # 全部测试
  python test_rag.py --unit    # 仅单元测试 (不需服务器)
  python test_rag.py --api     # 仅 API 端到端测试
"""

import json
import sys
import os
import asyncio
import urllib.request

# 确保项目根目录在 path 中
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

BASE_URL = "http://localhost:8000"

# ─── 测试结果统计 ───────────────────────────────────────

passed = 0
failed = 0
skipped = 0


def ok(name, detail=""):
    global passed
    passed += 1
    print(f"  [PASS] {name}" + (f" -- {detail}" if detail else ""))


def fail(name, detail=""):
    global failed
    failed += 1
    print(f"  [FAIL] {name}" + (f" -- {detail}" if detail else ""))


def section(title):
    print(f"\n{'='*60}")
    print(f"  {title}")
    print(f"{'='*60}")


# ─── HTTP 工具 ─────────────────────────────────────────

def http_json(method, url, payload=None, timeout=120):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


# ═════════════════════════════════════════════════════
#  单元测试
# ═════════════════════════════════════════════════════

def test_parse_variants():
    section("单元测试: _parse_variants 查询扩展输出解析")
    from kb_qa import _parse_variants

    cases = [
        ('{"variants": ["氢能汽车", "加氢站建设"]}', ["氢能汽车", "加氢站建设"], "纯 JSON"),
        ('```json\n{"variants": ["甲"]}\n```', ["甲"], "代码块包裹"),
        ('思考: 用户想问氢能。\n{"variants": ["氢能源政策"]}\n结束', ["氢能源政策"], "思考文本+JSON"),
        ('{"variants": [1, 2, "ok"]}', ["ok"], "非字符串元素过滤"),
        ('{"variants": "notalist"}', [], "variants 非列表"),
        ('{"foo": 1}', [], "无 variants 键"),
        ('完全不是 JSON', [], "纯文本"),
    ]
    for raw, expected, label in cases:
        got = _parse_variants(raw)
        if got == expected:
            ok(f"{label}", f"{got}")
        else:
            fail(f"{label}", f"期望 {expected}, 实际 {got}")


def _make_store():
    """构造内存态 KnowledgeBaseStore (无持久化, 走关键词+hash 向量内存路径)"""
    from knowledge_base import KnowledgeBaseStore, KnowledgeChunk, KnowledgeDocument

    store = KnowledgeBaseStore(persistence=None, chroma=None)
    return store, KnowledgeChunk, KnowledgeDocument


def test_search_multi():
    section("单元测试: search_multi 多查询融合检索")
    from knowledge_base import KnowledgeBaseStore, KnowledgeChunk, KnowledgeDocument

    store = KnowledgeBaseStore(persistence=None, chroma=None)
    ns = "kb:test-rag-multi"
    chunks = store._get_chunks_namespace(ns)
    docs = store._get_docs_namespace(ns)

    texts = {
        "d_h2": "氢能源汽车依赖加氢站基础设施, 加氢站建设成本高是推广的主要瓶颈。",
        "d_li": "废旧锂电池回收需要先放电处理, 再进行材料分离与提炼, 流程复杂。",
        "d_org": "公司本季度完成了组织架构调整, 新设立了三个事业部。",
    }
    for doc_id, text in texts.items():
        docs[doc_id] = KnowledgeDocument(
            doc_id=doc_id, title=f"文档{doc_id}", source_type="text", source_path="",
        )
        chunks[f"c_{doc_id}"] = KnowledgeChunk(
            chunk_id=f"c_{doc_id}", doc_id=doc_id, chunk_index=0, text=text,
        )

    async def run():
        # 多查询: 一条问氢能、一条问锂电池 → 两路都应召回
        results = await store.search_multi(
            ns, ["氢能源汽车的发展瓶颈", "锂电池回收流程"], limit=5,
        )
        return results

    results = asyncio.run(run())
    hit_docs = {r.chunk.doc_id for r in results}
    if "d_h2" in hit_docs and "d_li" in hit_docs:
        ok("多查询两路召回", f"命中 {sorted(hit_docs)}, scores={[round(r.score,3) for r in results]}")
    else:
        fail("多查询两路召回", f"期望命中 d_h2 与 d_li, 实际 {sorted(hit_docs)}")

    if results and "d_org" not in hit_docs:
        ok("无关内容被过滤", "d_org 未出现在结果中")
    else:
        fail("无关内容被过滤", "d_org 不应出现")


def test_near_dup_suppression():
    section("单元测试: 近重复抑制 (证据多样性)")
    from knowledge_base import KnowledgeBaseStore, KnowledgeChunk, KnowledgeDocument

    store = KnowledgeBaseStore(persistence=None, chroma=None)
    ns = "kb:test-rag-dedup"
    chunks = store._get_chunks_namespace(ns)
    docs = store._get_docs_namespace(ns)

    base = "公司将于下季度发布新款智能手表产品, 支持血氧检测和心电图功能。"
    docs["d_dup"] = KnowledgeDocument(
        doc_id="d_dup", title="重复文档", source_type="text", source_path="",
    )
    # 两条近乎相同的分块 (滑窗重叠场景常见)
    chunks["c_dup1"] = KnowledgeChunk(chunk_id="c_dup1", doc_id="d_dup", chunk_index=0, text=base)
    chunks["c_dup2"] = KnowledgeChunk(chunk_id="c_dup2", doc_id="d_dup", chunk_index=1, text=base)
    # 一条无关分块
    chunks["c_other"] = KnowledgeChunk(
        chunk_id="c_other", doc_id="d_dup", chunk_index=2,
        text="年报显示营收增长百分之二十, 海外市场贡献过半。",
    )

    async def run():
        return await store.search_multi(ns, ["新款智能手表什么时候发布"], limit=5)

    results = asyncio.run(run())
    dup_hits = [r for r in results if r.chunk.chunk_id in ("c_dup1", "c_dup2")]
    if len(results) >= 1 and len(dup_hits) == 1:
        ok("近重复块只保留一条", f"返回 {[r.chunk.chunk_id for r in results]}")
    elif len(results) == 0:
        fail("近重复块只保留一条", "检索结果为空 (检查关键词阈值)")
    else:
        fail("近重复块只保留一条", f"重复块数量 {len(dup_hits)} (期望 1)")


def test_chunk_text_regression():
    section("单元测试: chunk_text 分块回归")
    from knowledge_base import KnowledgeBaseStore

    empty = KnowledgeBaseStore.chunk_text("")
    if empty == []:
        ok("空文本返回空列表")
    else:
        fail("空文本返回空列表", f"实际 {empty}")

    text = "第一句话。" * 200  # 1000 字
    chunks = KnowledgeBaseStore.chunk_text(text, chunk_size=200, overlap=20)
    if chunks and all(len(c) <= 260 for c in chunks) and sum(len(c) for c in chunks) >= 900:
        ok("长文本分块尺寸与覆盖", f"{len(chunks)} 块, 总字数 {sum(len(c) for c in chunks)}")
    else:
        fail("长文本分块尺寸与覆盖", f"{len(chunks)} 块, 尺寸 {[len(c) for c in chunks[:5]]}")

    short = KnowledgeBaseStore.chunk_text("只有一句话")
    if short == ["只有一句话"]:
        ok("短文本单块返回")
    else:
        fail("短文本单块返回", f"实际 {short}")


def test_lc_hybrid_retrieval():
    section("单元测试: LC-RAG 混合检索 (关键词融合 + 近重复抑制)")
    try:
        import lc_rag
    except Exception as e:
        print(f"  [SKIP] LangChain 未安装, 跳过 LC 测试 ({e})")
        global skipped
        skipped += 1
        return

    import tempfile

    prize_text = (
        "七、奖金与合规。奖金是多少？一等奖 1 队 8.0 万元，"
        "二等奖 2 队每队 5.0 万元，三等奖 6 队每队 3.0 万元。另设奖杯与证书。"
    )
    noise_text = "智能体平台部署需要安装依赖并配置环境，智能体支持多种工具调用。" * 3

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        # 注: chromadb 客户端缓存会锁住数据文件, Windows 下无法即时删除临时目录,
        # ignore_cleanup_errors=True 让其留在 %TEMP% 由系统清理
        old_path = lc_rag.LC_CHROMA_PATH
        lc_rag.LC_CHROMA_PATH = tmp
        try:
            ns = "kb:test-lc-hybrid"
            lc_rag.ingest(ns, "奖金文档", prize_text)
            lc_rag.ingest(ns, "智能体噪音文档", noise_text)
            # 重复导入 (滑窗重叠/二次导入场景) → 应被近重复抑制
            lc_rag.ingest(ns, "奖金文档-重复", prize_text)

            store = lc_rag._get_store(ns)
            scored = lc_rag._retrieve(store, "智能体比赛奖金是多少", 5)

            hit_prize = [s for s in scored if "奖金是多少" in (s["doc"].page_content or "")]
            prize_dup_count = len(hit_prize)
            if scored and prize_dup_count == 1:
                ok(
                    "奖金块被融合召回且去重",
                    f"rank={scored.index(hit_prize[0]) + 1}/{len(scored)} "
                    f"fused={round(hit_prize[0]['score'],3)} "
                    f"(vec={round(hit_prize[0]['vec'],3)} kw={round(hit_prize[0]['kw'],3)})",
                )
            else:
                fail(
                    "奖金块被融合召回且去重",
                    f"命中奖金块 {prize_dup_count} 条 (期望 1), 全部: "
                    f"{[(round(s['score'],3), (s['doc'].page_content or '')[:16]) for s in scored]}",
                )
            # 关键行为: 奖金块必须进入证据列表 (旧版纯向量门控会把它过滤掉)
            if hit_prize:
                ok("奖金块进入 LLM 证据列表", "混合融合生效")
            else:
                fail("奖金块进入 LLM 证据列表", "奖金块被门控过滤 (融合未生效)")
        finally:
            lc_rag.LC_CHROMA_PATH = old_path


def test_web_fallback_parsers():
    section("单元测试: Web 回退 — Bing/DDG 结果解析 + 跳转链解码")
    import base64

    from web_fallback import decode_bing_url, parse_bing_results, parse_ddg_results

    # decode_bing_url: 直接链接原样返回
    direct = "https://developer.huawei.com/consumer/cn/develop/"
    if decode_bing_url(direct) == direct:
        ok("直接链接不处理")
    else:
        fail("直接链接不处理", f"实际 {decode_bing_url(direct)}")

    # decode_bing_url: bing.com/ck/a 跳转链 (u=a1<base64url> 无填充) 解码
    target = "https://example.com/dev"
    u = "a1" + base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
    redirect = f"https://www.bing.com/ck/a?!&&p=abc&u={u}"
    got = decode_bing_url(redirect)
    if got == target:
        ok("ck/a 跳转链解码", got)
    else:
        fail("ck/a 跳转链解码", f"期望 {target}, 实际 {got}")

    # decode_bing_url: 非 a1 前缀 → 原样返回
    weird = "https://www.bing.com/ck/a?!&&u=xyz123"
    if decode_bing_url(weird) == weird:
        ok("异常前缀原样返回")
    else:
        fail("异常前缀原样返回", f"实际 {decode_bing_url(weird)}")

    # parse_bing_results: 有机结果 + 跳转链 + 非法 URL 过滤
    bing_html = (
        '<html><body><ol id="b_results">'
        '<li class="b_algo"><h2><a href="https://example.com/arkts-guide">ArkTS 开发指南</a></h2>'
        '<div class="b_caption"><p>ArkTS 是 HarmonyOS 应用开发语言。</p></div></li>'
        f'<li class="b_algo"><h2><a href="{redirect}">跳转链接</a></h2>'
        '<div class="b_caption"><p>通过跳转访问的结果。</p></div></li>'
        '<li class="b_algo"><h2><a href="javascript:void(0)">无效链接</a></h2></li>'
        '<li class="b_no">广告与非有机结果</li>'
        '</ol></body></html>'
    )
    hits = parse_bing_results(bing_html, max_results=5)
    if len(hits) == 2 and hits[0].title == "ArkTS 开发指南" and hits[0].url == "https://example.com/arkts-guide":
        ok("Bing 解析: 标题/链接/过滤", f"{len(hits)} 条")
    else:
        fail("Bing 解析: 标题/链接/过滤", f"实际 {[(h.title, h.url) for h in hits]}")
    if hits and hits[0].snippet == "ArkTS 是 HarmonyOS 应用开发语言。":
        ok("Bing 解析: 摘要抽取")
    else:
        fail("Bing 解析: 摘要抽取", f"实际 {hits[0].snippet if hits else None}")
    if len(hits) == 2 and hits[1].url == target:
        ok("Bing 解析: 跳转链接还原", hits[1].url)
    else:
        fail("Bing 解析: 跳转链接还原", f"实际 {hits[1].url if len(hits) > 1 else None}")

    # parse_bing_results: max_results 截断
    if len(parse_bing_results(bing_html, max_results=1)) == 1:
        ok("Bing 解析: max_results 截断")
    else:
        fail("Bing 解析: max_results 截断")

    # parse_ddg_results: uddg 重定向解码 + 非 http 过滤 (备选引擎)
    ddg_html = (
        '<html><body>'
        '<div class="result results_links">'
        '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fhyde&amp;rut=xyz">HyDE 论文</a>'
        '<a class="result__snippet">Hypothetical Document Embeddings。</a>'
        '</div>'
        '<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=ftp%3A%2F%2Fbad">无效协议</a></div>'
        '</body></html>'
    )
    dhits = parse_ddg_results(ddg_html, max_results=5)
    if len(dhits) == 1 and dhits[0].url == "https://example.com/hyde" and dhits[0].title == "HyDE 论文":
        ok("DDG 解析: uddg 解码 + 过滤", dhits[0].url)
    else:
        fail("DDG 解析: uddg 解码 + 过滤", f"实际 {[(h.title, h.url) for h in dhits]}")


def test_hits_match_query():
    section("单元测试: _hits_match_query 相关性下限校验")
    from web_fallback import WebSearchHit, _hits_match_query

    good = [WebSearchHit(title="HarmonyOS 官网", url="https://x.cn", snippet="鸿蒙操作系统")]
    junk = [WebSearchHit(title="Google 翻译", url="https://translate.google.cn", snippet="请收藏我们的网址")]
    # 中文无词边界: 必须按 2-gram 匹配 (整句 token 匹配是回归 bug)
    zh_concept = [WebSearchHit(title="量子（现代物理概念）_百度百科", url="https://baike.baidu.com/x", snippet="量子是现代物理的重要概念")]
    cases = [
        ("HarmonyOS NEXT 是什么系统?", good, True, "命中 2 个片段 (词+2-gram) → 相关"),
        ("HarmonyOS NEXT 是什么系统?", junk, False, "零命中 → 反爬降级结果"),
        # 长查询 (片段>3) 要求命中 2 个: 只命中"量子"1 个的泛概念页 → 弱相关
        ("量子计算机目前有哪些主要的技术路线?", zh_concept, False, "长查询仅命中 1 个 2-gram → 弱相关"),
        # 短查询 (片段<=3) 只要求命中 1 个
        ("量子计算", zh_concept, True, "短查询命中 1 个 2-gram → 相关"),
        ("", junk, True, "空查询跳过校验"),
        ("量子计算", [], True, "无结果跳过校验"),
    ]
    for query, hits, expected, label in cases:
        got = _hits_match_query(query, hits)
        if got == expected:
            ok(label)
        else:
            fail(label, f"期望 {expected}, 实际 {got}")


def test_web_answer_to_api():
    section("单元测试: WebAnswerResult.to_api 序列化")
    from web_fallback import WebAnswerResult, WebSource

    r = WebAnswerResult(
        answer="答案正文[1]", grounded=True, reason="测试",
        sources=[WebSource(index=1, title="标题", url="https://example.com", snippet="摘要" * 200, excerpt="正文摘录")],
        elapsed_ms=1234.6, search_ms=100.4, fetch_ms=200.4, llm_ms=900.2,
    )
    api = r.to_api()
    checks = [
        (api.get("gate") == "WEB", "grounded=True → gate=WEB"),
        (api.get("citations") == [], "citations 保持空数组 (与 QAResponse 形状对齐)"),
        (isinstance(api.get("sources"), list) and len(api["sources"]) == 1, "sources 序列化"),
        (api["sources"][0].get("url") == "https://example.com", "来源 URL"),
        (len(api["sources"][0].get("snippet", "")) <= 201, "snippet 截断"),
        (api.get("elapsedMs") == 1235 and api.get("searchMs") == 100, "耗时取整"),
    ]
    for cond, label in checks:
        if cond:
            ok(label)
        else:
            fail(label, f"实际 {api}")

    r2 = WebAnswerResult(answer="", grounded=False, reason="网络搜索不可用或无结果", error="bing: timeout")
    api2 = r2.to_api()
    if api2.get("gate") == "WEB-FAIL" and api2.get("error") == "bing: timeout":
        ok("grounded=False → gate=WEB-FAIL + error 保留")
    else:
        fail("grounded=False → gate=WEB-FAIL + error 保留", f"实际 {api2}")


def test_hyde_gate():
    section("单元测试: HyDE 开关门控")
    import kb_qa

    if os.environ.get("RAG_HYDE"):
        print("  [SKIP] 环境变量 RAG_HYDE 已设置, 跳过默认值断言")
        return
    if kb_qa.HYDE_ENABLED is False:
        ok("RAG_HYDE 默认关闭 (hash 向量场景收益有限)")
    else:
        fail("RAG_HYDE 默认关闭", f"实际 HYDE_ENABLED={kb_qa.HYDE_ENABLED}")

    got = asyncio.run(kb_qa._hyde_passage("任意问题"))
    if got == ("", 0.0):
        ok("关闭状态下 _hyde_passage 返回空段落")
    else:
        fail("关闭状态下 _hyde_passage 返回空段落", f"实际 {got}")


def run_unit_tests():
    test_parse_variants()
    test_search_multi()
    test_near_dup_suppression()
    test_chunk_text_regression()
    test_lc_hybrid_retrieval()
    test_web_fallback_parsers()
    test_hits_match_query()
    test_web_answer_to_api()
    test_hyde_gate()


# ═════════════════════════════════════════════════════
#  API 端到端测试
# ═════════════════════════════════════════════════════

def _find_session_with_docs():
    """从 SQLite 找一个有知识库文档的 sessionId"""
    import sqlite3

    db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "assistant.db")
    if not os.path.isfile(db_path):
        return None
    try:
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT namespace, SUM(chunk_count) AS chunks FROM kb_documents "
                "GROUP BY namespace ORDER BY chunks DESC"
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return None
    for namespace, chunks in rows:
        if namespace.startswith("kb:") and (chunks or 0) > 0:
            return namespace[3:]
    return None


def run_api_tests():
    global skipped
    section("API 端到端: /api/kb/search + /api/kb/ask")

    # 服务器存活
    try:
        status, health = http_json("GET", f"{BASE_URL}/api/health", timeout=10)
        if status == 200:
            ok("服务器存活", f"model={health.get('model')}")
        else:
            fail("服务器存活", f"HTTP {status}")
            return
    except Exception as e:
        print(f"  [SKIP] 服务器未运行 ({e}), 跳过 API 测试")
        skipped += 1
        return

    session_id = _find_session_with_docs()
    if not session_id:
        print("  [SKIP] SQLite 中没有带文档的会话, 跳过后续 API 测试")
        skipped += 1
        return
    ok("找到有文档的会话", f"sessionId={session_id[:24]}...")

    # /api/kb/search
    try:
        status, body = http_json("POST", f"{BASE_URL}/api/kb/search", {
            "sessionId": session_id, "query": "知识库",
        })
        if status == 200 and "results" in body:
            ok("POST /api/kb/search", f"count={body.get('count')}")
        else:
            fail("POST /api/kb/search", f"HTTP {status}, body={str(body)[:120]}")
    except Exception as e:
        fail("POST /api/kb/search", str(e))

    # /api/kb/ask (真实 LLM 链路: 查询扩展 + 多路检索 + 门控)
    try:
        status, body = http_json("POST", f"{BASE_URL}/api/kb/ask", {
            "sessionId": session_id, "question": "知识库里主要讲了什么内容?",
            "topK": 5,
        }, timeout=180)
        if status != 200:
            fail("POST /api/kb/ask", f"HTTP {status}, body={str(body)[:200]}")
            return
        required_keys = ["answer", "grounded", "gate", "source", "hydeMs", "expandMs", "queryVariants", "citations"]
        missing = [k for k in required_keys if k not in body]
        if missing:
            fail("POST /api/kb/ask 响应字段", f"缺少 {missing}")
        else:
            ok(
                "POST /api/kb/ask 响应字段",
                f"gate={body.get('gate')} grounded={body.get('grounded')} "
                f"variants={body.get('queryVariants')} expandMs={body.get('expandMs')}",
            )
        if body.get("gate") in ("G1", "G2", "G3", "G4", "PASS"):
            ok("gate 取值合法", f"gate={body.get('gate')}")
        else:
            fail("gate 取值合法", f"gate={body.get('gate')}")
        if isinstance(body.get("expandMs"), int) and body.get("expandMs", 0) >= 0:
            ok("expandMs 耗时埋点存在", f"{body.get('expandMs')}ms")
        else:
            fail("expandMs 耗时埋点存在", f"实际 {body.get('expandMs')!r}")
        if body.get("source") == "kb":
            ok("纯 KB 模式 source=kb")
        else:
            fail("纯 KB 模式 source=kb", f"实际 {body.get('source')!r}")
    except Exception as e:
        fail("POST /api/kb/ask", str(e))

    # /api/kb/ask mode=auto (查询路由: KB 优先, 门控拒答 → Web 搜索兜底; 需要外网)
    try:
        status, body = http_json("POST", f"{BASE_URL}/api/kb/ask", {
            "sessionId": session_id, "question": "量子计算机目前有哪些主要的技术路线?",
            "mode": "auto", "topK": 5,
        }, timeout=300)
        if status != 200:
            fail("POST /api/kb/ask mode=auto", f"HTTP {status}, body={str(body)[:200]}")
        elif body.get("source") == "web":
            web_ok = (
                body.get("gate") == "WEB"
                and body.get("grounded") is True
                and isinstance(body.get("sources"), list) and len(body["sources"]) > 0
                and bool(body.get("answer"))
                and body.get("kbGate") in ("G1", "G2", "G3", "G4")
            )
            if web_ok:
                ok(
                    "mode=auto 查询路由 → Web 兜底",
                    f"kbGate={body.get('kbGate')} sources={len(body['sources'])} "
                    f"elapsed={body.get('elapsedMs')}ms",
                )
            else:
                fail("mode=auto 查询路由 → Web 兜底", f"字段校验失败: {str(body)[:200]}")
        elif body.get("grounded") is False and "webFallback" in body:
            # 无外网/搜索失败: 保留 KB 拒答 + 失败信息, 不把失败当"网上也没有"
            ok(
                "mode=auto Web 兜底失败时降级为 KB 拒答",
                f"gate={body.get('gate')} webFallback={str(body.get('webFallback'))[:80]}",
            )
        else:
            fail("mode=auto 查询路由", f"意外响应: {str(body)[:200]}")
    except Exception as e:
        fail("POST /api/kb/ask mode=auto", str(e))


# ─── 主入口 ────────────────────────────────────────────

if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    print(f"\nRAG 检索优化测试套件 (mode={mode or 'all'})")

    if mode in ("", "--unit"):
        run_unit_tests()
    if mode in ("", "--api"):
        run_api_tests()

    print(f"\n{'='*60}")
    print(f"  结果: {passed} 通过, {failed} 失败, {skipped} 跳过")
    print(f"{'='*60}\n")
    sys.exit(1 if failed else 0)
