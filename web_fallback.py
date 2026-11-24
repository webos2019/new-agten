"""
Web 回退 — C-RAG 风格的兜底问答: 知识库四层门控拒答后, 转向网络搜索。

流程:
  1. 网页搜索 (Bing 主引擎, 无需 API key; DuckDuckGo HTML 备选)
  2. 并发抓取 top 结果页正文摘录 (httpx, 截断控制)
  3. LLM 基于网页摘录做引用式回答, 输出 JSON {grounded, answer, used}
  4. 结果明确标注 source="web", 与知识库回答严格区分;
     搜索不可用/无结果/LLM 判定证据不足时返回 grounded=False, 由调用方保留原拒答

与 kb_qa 的受控问答的关系:
  - 受控问答 (source="kb") 只信知识库, 这是默认且不可动摇的行为;
  - Web 回退只在调用方显式请求 (mode="auto") 且知识库拒答后触发,
    答案永远带"来自网络"标识, 不会伪装成知识库内容。

配置 (.env):
  RAG_WEB_FALLBACK=1        auto 模式下门控拒答后是否启用 Web 回退
  RAG_WEB_MAX_RESULTS=5     搜索结果条数上限
  RAG_WEB_FETCH_PAGES=2     抓取正文的结果页数量 (0 = 只用搜索摘要)
  RAG_WEB_TIMEOUT=15        单个网络请求超时 (秒)
  RAG_WEB_MAX_PAGE_CHARS=2000  单页正文摘录字符上限
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from dotenv import load_dotenv

from deepseek import chat_completion

load_dotenv()


# ─── 配置 ──────────────────────────────────────────────

WEB_FALLBACK_ENABLED = (os.getenv("RAG_WEB_FALLBACK", "1") or "1").strip().lower() not in (
    "0", "off", "false", "no",
)
WEB_MAX_RESULTS = max(1, min(int(os.getenv("RAG_WEB_MAX_RESULTS", "5") or 5), 10))
WEB_FETCH_PAGES = max(0, min(int(os.getenv("RAG_WEB_FETCH_PAGES", "2") or 2), WEB_MAX_RESULTS))
WEB_TIMEOUT = max(5, min(int(os.getenv("RAG_WEB_TIMEOUT", "15") or 15), 60))
WEB_MAX_PAGE_CHARS = max(500, int(os.getenv("RAG_WEB_MAX_PAGE_CHARS", "2000") or 2000))

_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
_HEADERS = {"User-Agent": _WEB_UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}

# 单条 LLM 证据 (网页摘录) 的字符上限
_MAX_WEB_EVIDENCE_CHARS = 1200


# ─── 数据结构 ──────────────────────────────────────────

@dataclass
class WebSearchHit:
    """单条搜索结果"""
    title: str
    url: str
    snippet: str


@dataclass
class WebSource:
    """答案引用的网络来源 (搜索结果 + 可选正文摘录)"""
    index: int              # 来源编号 (1-based, 对应 prompt 里的 [n])
    title: str
    url: str
    snippet: str
    excerpt: str = ""       # 页面正文摘录 (抓取失败时为空)

    def to_api(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet[:200] + ("…" if len(self.snippet) > 200 else ""),
            "excerpt": self.excerpt[:200] + ("…" if len(self.excerpt) > 200 else ""),
        }


@dataclass
class WebAnswerResult:
    """Web 回退问答结果"""
    answer: str
    grounded: bool                     # True = 网页证据足以回答
    reason: str
    sources: list[WebSource] = field(default_factory=list)
    error: str = ""                    # 搜索不可用等底层错误 (grounded=False 时区分原因)
    elapsed_ms: float = 0.0
    search_ms: float = 0.0
    fetch_ms: float = 0.0
    llm_ms: float = 0.0

    def to_api(self) -> dict[str, Any]:
        return {
            "answer": self.answer,
            "grounded": self.grounded,
            "reason": self.reason,
            "gate": "WEB" if self.grounded else "WEB-FAIL",
            "topScore": 0.0,
            "citations": [],                 # 与 QAResponse.to_api 形状对齐, 前端统一渲染
            "sources": [s.to_api() for s in self.sources],
            "error": self.error,
            "elapsedMs": round(self.elapsed_ms),
            "searchMs": round(self.search_ms),
            "fetchMs": round(self.fetch_ms),
            "llmMs": round(self.llm_ms),
        }


# ─── HTML 工具 ─────────────────────────────────────────

def _strip_html(raw: str) -> str:
    """去掉 script/style/标签, 压缩空白 (页面正文抽取用)"""
    text = re.sub(r"<script[^>]*>[\s\S]*?</script>", "", raw, flags=re.IGNORECASE)
    text = re.sub(r"<style[^>]*>[\s\S]*?</style>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", text).strip()


def decode_bing_url(href: str) -> str:
    """Bing 有机结果偶尔是 bing.com/ck/a?...&u=a1<base64url> 跳转链, 解码出真实 URL"""
    if not href or "bing.com/ck/" not in href:
        return href
    try:
        u = parse_qs(urlparse(href).query).get("u", [""])[0]
        if u.startswith("a1"):
            padded = u[2:] + "=" * (-len(u[2:]) % 4)
            decoded = base64.urlsafe_b64decode(padded).decode("utf-8", errors="ignore")
            if decoded.startswith("http"):
                return decoded
    except Exception:
        pass
    return href


def _decode_ddg_url(href: str) -> str:
    """DDG HTML 结果的 href 是 //duckduckgo.com/l/?uddg=<urlencoded>, 解码出真实 URL"""
    if not href:
        return href
    try:
        qs = parse_qs(urlparse(href).query)
        uddg = qs.get("uddg", [""])[0]
        if uddg:
            from urllib.parse import unquote
            return unquote(uddg)
    except Exception:
        pass
    return href


def parse_bing_results(html: str, max_results: int = 5) -> list[WebSearchHit]:
    """解析 Bing 结果页: li.b_algo > h2 a (标题/链接) + .b_caption p (摘要)"""
    from bs4 import BeautifulSoup

    hits: list[WebSearchHit] = []
    seen: set[str] = set()
    soup = BeautifulSoup(html, "html.parser")
    for li in soup.select("li.b_algo"):
        a = li.select_one("h2 a") or li.select_one("a")
        if a is None:
            continue
        title = a.get_text(strip=True)
        url = decode_bing_url(a.get("href") or "")
        if not title or not url.startswith("http") or url in seen:
            continue
        cap = li.select_one(".b_caption p") or li.select_one("p")
        snippet = cap.get_text(" ", strip=True) if cap is not None else ""
        seen.add(url)
        hits.append(WebSearchHit(title=title, url=url, snippet=snippet))
        if len(hits) >= max_results:
            break
    return hits


def parse_ddg_results(html: str, max_results: int = 5) -> list[WebSearchHit]:
    """解析 DuckDuckGo HTML 结果页 (备选引擎)"""
    from bs4 import BeautifulSoup

    hits: list[WebSearchHit] = []
    seen: set[str] = set()
    soup = BeautifulSoup(html, "html.parser")
    for div in soup.select("div.result"):
        a = div.select_one("a.result__a")
        if a is None:
            continue
        title = a.get_text(strip=True)
        url = _decode_ddg_url(a.get("href") or "")
        if not title or not url.startswith("http") or url in seen:
            continue
        sn = div.select_one("a.result__snippet")
        snippet = sn.get_text(" ", strip=True) if sn is not None else ""
        seen.add(url)
        hits.append(WebSearchHit(title=title, url=url, snippet=snippet))
        if len(hits) >= max_results:
            break
    return hits


# ─── 搜索 + 抓取 ───────────────────────────────────────

def _hits_match_query(query: str, hits: list[WebSearchHit]) -> bool:
    """粗相关性校验: 结果与查询的可匹配片段数达到下限。

    可匹配片段 = 英文/数字词 + 中文 2-gram (中文无词边界, `\\w` 会把整句
    拼成一个 token 导致永远匹配不上, 必须切 2-gram)。
    下限: 查询片段总数 <= 3 时要求命中 1 个, 否则要求命中 2 个 ——
    Bing 对自然语言长句经常只按个别词返回弱相关导航页
    (如问"华为鸿蒙系统是什么"却返回华为公司主页), 靠命中数下限识别。

    用途: 识别 Bing 反爬降级页与弱相关结果, 触发候选查询重试,
    避免把垃圾证据喂给 LLM。
    """
    q = (query or "").lower()
    if not q or not hits:
        return True
    needles: set[str] = set(re.findall(r"[a-z0-9]+", q))
    for seg in re.findall(r"[\u4e00-\u9fff]+", q):
        for i in range(len(seg) - 1):
            needles.add(seg[i:i + 2])
    if not needles:
        return True
    min_match = 1 if len(needles) <= 3 else 2
    for h in hits[:3]:
        hay = f"{h.title} {h.snippet}".lower()
        if sum(1 for t in needles if t in hay) >= min_match:
            return True
    return False


async def _bing_search(query: str, max_results: int) -> tuple[list[WebSearchHit], str]:
    """Bing 搜索 (国内可达, 无需 key)。解析失败/无结果时返回 ([], err)。"""
    try:
        async with httpx.AsyncClient(timeout=WEB_TIMEOUT, follow_redirects=True) as client:
            resp = await client.get(
                "https://www.bing.com/search",
                params={"q": query, "setlang": "zh-CN"},
                headers=_HEADERS,
            )
        if resp.status_code != 200:
            return [], f"bing HTTP {resp.status_code}"
        return parse_bing_results(resp.text, max_results), ""
    except Exception as e:
        return [], f"bing: {e}"


async def _ddg_search(query: str, max_results: int) -> tuple[list[WebSearchHit], str]:
    """DuckDuckGo HTML 搜索 (部分地区不可达, 备选引擎)。"""
    try:
        async with httpx.AsyncClient(timeout=WEB_TIMEOUT, follow_redirects=True) as client:
            resp = await client.post(
                "https://html.duckduckgo.com/html/",
                data={"q": query},
                headers={"User-Agent": _WEB_UA},
            )
        if resp.status_code != 200:
            return [], f"ddg HTTP {resp.status_code}"
        return parse_ddg_results(resp.text, max_results), ""
    except Exception as e:
        return [], f"ddg: {e}"


async def search_web(query: str, max_results: int = 0) -> tuple[list[WebSearchHit], str]:
    """单查询网页搜索: Bing 主引擎, DDG 备选。返回 (hits, error)。"""
    n = max_results or WEB_MAX_RESULTS
    errors: list[str] = []

    hits, err = await _bing_search(query, n)
    if hits and _hits_match_query(query, hits):
        return hits, ""
    if hits:
        errors.append("bing 返回弱相关结果 (疑似反爬降级页)")
    elif err:
        errors.append(err)

    hits, err = await _ddg_search(query, n)
    if hits and _hits_match_query(query, hits):
        return hits, ""
    if err:
        errors.append(err)

    return [], "; ".join(errors)


async def search_best(
    candidates: list[str], max_results: int = 0
) -> tuple[list[WebSearchHit], str]:
    """多候选查询搜索 (Web 回退主路径): 关键词短语优先, 逐个尝试直到结果相关。

    自然语言长句直接当搜索查询效果很差 (搜索引擎只按个别词命中, 返回
    弱相关导航页), 所以 KB 路径已生成的查询变体 (关键词短语) 应排在
    原始问题前面。Bing 全部候选都不相关时才试 DDG (国内不可达, 避免每次
    白等超时)。所有引擎都失败时返回最后一批非空结果, 交 LLM 自行裁决。

    返回 (hits, error); hits 可能为空。
    """
    n = max_results or WEB_MAX_RESULTS
    queries = [q.strip() for q in (candidates or []) if q and q.strip()]
    if not queries:
        return [], "无候选查询"

    weak_hits: list[WebSearchHit] = []
    errors: list[str] = []

    for q in queries:
        hits, err = await _bing_search(q, n)
        if hits and _hits_match_query(q, hits):
            return hits, ""
        if hits and not weak_hits:
            weak_hits = hits       # 弱相关结果留作兜底 (首个候选的通常最贴关键词)
        elif err:
            errors.append(err)

    # Bing 全部候选失败 → DDG 只试首个 (最贴关键词的) 候选, 控制延迟
    hits, err = await _ddg_search(queries[0], n)
    if hits and _hits_match_query(queries[0], hits):
        return hits, ""
    if err:
        errors.append(err)

    if weak_hits:
        return weak_hits, "; ".join(errors) or "全部候选查询仅返回弱相关结果"
    return [], "; ".join(errors) or "无搜索结果"


async def fetch_page_excerpt(url: str, max_chars: int = 0) -> str:
    """抓取页面并抽取正文摘录 (失败返回空串, 不抛异常)"""
    if not url.lower().startswith("http"):
        return ""
    try:
        async with httpx.AsyncClient(timeout=WEB_TIMEOUT, follow_redirects=True) as client:
            resp = await client.get(url, headers=_HEADERS)
        if resp.status_code != 200:
            return ""
        return _strip_html(resp.text)[: (max_chars or WEB_MAX_PAGE_CHARS)]
    except Exception:
        return ""


# ─── LLM 引用式回答 ────────────────────────────────────

_WEB_SYSTEM_PROMPT = """你是一个基于网络搜索结果的问答助手。你唯一的信息来源是用户消息中给出的【网页摘录】。

铁律:
1. 只能使用【网页摘录】中的内容回答, 不得使用你自己的先验知识补全。
2. 回答中每个事实性陈述都必须来自某条网页摘录, 并在句末标注来源编号, 如 [1] 或 [2][3]。
3. 如果摘录中没有足够信息回答问题, 必须判定 grounded=false, 不得拼凑。
4. 回答用简体中文, 简洁直接, 不超过 300 字。

输出格式: 必须是且仅是一个 JSON 对象, 不要包裹 markdown 代码块, 不要有任何额外文字。
{
  "grounded": true 或 false,
  "answer": "回答正文; grounded 为 false 时填空字符串",
  "used": [用到的来源编号, 整数数组; grounded 为 false 时填空数组]
}"""


def _build_web_evidence(sources: list[WebSource]) -> str:
    """把搜索结果 + 正文摘录拼成带编号的证据块"""
    parts: list[str] = []
    for s in sources:
        block = f"[{s.index}] 《{s.title}》\nURL: {s.url}"
        if s.snippet:
            block += f"\n搜索摘要: {s.snippet[:300]}"
        if s.excerpt:
            block += f"\n正文摘录: {s.excerpt[:_MAX_WEB_EVIDENCE_CHARS]}"
        parts.append(block)
    return "\n\n".join(parts)


def _parse_web_llm(raw: str) -> dict[str, Any] | None:
    """复用 kb_qa 的稳健 JSON 解析逻辑"""
    from kb_qa import _parse_llm_json
    return _parse_llm_json(raw)


async def answer_from_web(
    question: str,
    search_queries: list[str] | None = None,
) -> WebAnswerResult:
    """Web 回退主入口: 多候选搜索 → 抓取 → LLM 引用式回答。

    search_queries: 搜索候选查询 (关键词短语优先); 缺省用原始问题。
    自然语言长句直接搜索效果差, 调用方可传入 KB 路径已生成的查询变体。

    grounded=False 表示网络证据也不足以回答 (或搜索不可用, 见 error 字段),
    调用方应保留原知识库拒答, 不得把失败当成"网络上也没有"的断言。
    """
    t0 = time.perf_counter()
    question = (question or "").strip()
    if not question:
        return WebAnswerResult(answer="", grounded=False, reason="问题为空", error="empty question")

    # ── 1. 搜索 (多候选: 关键词短语优先, 逐个尝试直到相关) ──
    t_search = time.perf_counter()
    candidates = [q for q in (search_queries or []) if q and q.strip()] or [question]
    hits, search_err = await search_best(candidates)
    search_ms = (time.perf_counter() - t_search) * 1000
    if not hits:
        return WebAnswerResult(
            answer="", grounded=False,
            reason="网络搜索不可用或无结果",
            error=search_err,
            elapsed_ms=(time.perf_counter() - t0) * 1000,
            search_ms=search_ms,
        )

    # ── 2. 并发抓取 top 页面正文 ──
    sources: list[WebSource] = [
        WebSource(index=i + 1, title=h.title, url=h.url, snippet=h.snippet)
        for i, h in enumerate(hits)
    ]
    fetch_ms = 0.0
    if WEB_FETCH_PAGES > 0:
        t_fetch = time.perf_counter()
        excerpts = await asyncio.gather(
            *(fetch_page_excerpt(s.url) for s in sources[:WEB_FETCH_PAGES])
        )
        for s, ex in zip(sources[:WEB_FETCH_PAGES], excerpts):
            s.excerpt = ex
        fetch_ms = (time.perf_counter() - t_fetch) * 1000

    # ── 3. LLM 引用式回答 ──
    user_msg = (
        f"【网页摘录】\n{_build_web_evidence(sources)}\n\n"
        f"【用户问题】\n{question}\n\n"
        f"请严格按系统要求判断网页摘录能否回答该问题, 并以 JSON 输出。"
    )
    t_llm = time.perf_counter()
    try:
        resp = await chat_completion(
            messages=[
                {"role": "system", "content": _WEB_SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.0,
            max_tokens=4096,
        )
        raw = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        llm_ms = (time.perf_counter() - t_llm) * 1000
        return WebAnswerResult(
            answer="", grounded=False, reason=f"模型调用失败: {e}", error=str(e),
            elapsed_ms=(time.perf_counter() - t0) * 1000,
            search_ms=search_ms, fetch_ms=fetch_ms, llm_ms=llm_ms,
        )
    llm_ms = (time.perf_counter() - t_llm) * 1000

    parsed = _parse_web_llm(raw)
    if parsed is None:
        return WebAnswerResult(
            answer="", grounded=False, reason="模型输出无法解析",
            elapsed_ms=(time.perf_counter() - t0) * 1000,
            search_ms=search_ms, fetch_ms=fetch_ms, llm_ms=llm_ms,
        )
    if not parsed.get("grounded"):
        return WebAnswerResult(
            answer="", grounded=False, reason="网络搜索结果不足以直接回答该问题",
            elapsed_ms=(time.perf_counter() - t0) * 1000,
            search_ms=search_ms, fetch_ms=fetch_ms, llm_ms=llm_ms,
        )

    answer_text = str(parsed.get("answer") or "").strip()
    used_raw = parsed.get("used") or []
    used: list[int] = []
    for u in used_raw if isinstance(used_raw, list) else []:
        try:
            idx = int(u)
        except Exception:
            continue
        if 1 <= idx <= len(sources) and idx not in used:
            used.append(idx)

    if not answer_text or not used:
        return WebAnswerResult(
            answer="", grounded=False, reason="模型答案缺少合法来源引用",
            elapsed_ms=(time.perf_counter() - t0) * 1000,
            search_ms=search_ms, fetch_ms=fetch_ms, llm_ms=llm_ms,
        )

    used_sources = [sources[i - 1] for i in used]
    return WebAnswerResult(
        answer=answer_text,
        grounded=True,
        reason="答案来自网络搜索结果 (非知识库内容), 来源见 sources",
        sources=used_sources,
        elapsed_ms=(time.perf_counter() - t0) * 1000,
        search_ms=search_ms, fetch_ms=fetch_ms, llm_ms=llm_ms,
    )
