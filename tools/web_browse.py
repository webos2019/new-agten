"""网页浏览工具"""

import html
import json
import re
from typing import Any

import httpx

from tool_registry import tool_registry, ChatToolDefinition

GITHUB_REPO_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:[/?#].*)?$",
    re.IGNORECASE,
)
_DROP_BLOCKS_RE = re.compile(
    r"<(script|style|noscript|svg|nav|header|footer)[^>]*>[\s\S]*?</\1>",
    re.IGNORECASE,
)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def _html_to_text(raw: str) -> str:
    text = _DROP_BLOCKS_RE.sub(" ", raw)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    return _SPACE_RE.sub(" ", text).strip()


async def _fetch_github_repo(client: httpx.AsyncClient, owner: str, repo: str, max_chars: int) -> dict[str, Any] | None:
    """通过 GitHub API 获取仓库描述和 README，比解析 HTML 干净得多。"""
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/vnd.github+json",
    }
    try:
        meta_resp = await client.get(f"https://api.github.com/repos/{owner}/{repo}", headers=headers)
        if meta_resp.status_code != 200:
            return None
        meta = meta_resp.json()

        readme_text = ""
        readme_resp = await client.get(
            f"https://api.github.com/repos/{owner}/{repo}/readme",
            headers={**headers, "Accept": "application/vnd.github.raw+json"},
        )
        if readme_resp.status_code == 200:
            readme_text = readme_resp.text
    except Exception:
        return None

    lines = [
        f"仓库：{meta.get('full_name') or f'{owner}/{repo}'}",
        f"描述：{meta.get('description') or '（未填写）'}",
        f"主要语言：{meta.get('language') or '未知'}",
        f"Star：{meta.get('stargazers_count', 0)} · Fork：{meta.get('forks_count', 0)}",
    ]
    if meta.get("topics"):
        lines.append("主题：" + "、".join(meta["topics"]))
    if meta.get("pushed_at"):
        lines.append(f"最近更新：{meta['pushed_at']}")
    if readme_text.strip():
        lines.append("\nREADME：\n" + readme_text.strip())
    content = "\n".join(lines)
    truncated = len(content) > max_chars
    if truncated:
        content = content[:max_chars]
    return {
        "url": meta.get("html_url") or f"https://github.com/{owner}/{repo}",
        "content": content,
        "truncated": truncated,
        "source": "github-api",
    }


async def execute(args: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    url = str(args.get("url", "")).strip()
    max_chars = int(args.get("maxChars", 2000))

    if not url:
        return {"url": url, "error": "缺少 url 参数"}
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url

    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            repo_match = GITHUB_REPO_RE.match(url)
            if repo_match:
                repo_result = await _fetch_github_repo(client, repo_match.group(1), repo_match.group(2), max_chars)
                if repo_result:
                    return repo_result

            resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            if resp.status_code != 200:
                return {"url": url, "error": f"HTTP {resp.status_code}"}

            text = _html_to_text(resp.text)
            truncated = len(text) > max_chars
            if truncated:
                text = text[:max_chars]

            return {
                "url": url,
                "content": text,
                "truncated": truncated,
            }
    except Exception as e:
        return {"url": url, "error": f"网页浏览失败: {e}"}


def register():
    tool_registry.register(ChatToolDefinition(
        name="web_browse",
        description="浏览网页内容；对 GitHub 仓库链接会自动读取仓库描述与 README",
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "要浏览的网页URL"},
                "maxChars": {"type": "number", "description": "最大返回字符数，默认2000"},
            },
            "required": ["url"],
        },
        execute=execute,
        format_input=lambda args: f"浏览网页: {args.get('url', '')}",
        format_output=lambda r: json.dumps(r, ensure_ascii=False, default=str),
        planning_category="information",
        decision_weight=0.75,
        keywords=["网页", "网站", "URL", "浏览", "内容", "链接", "github"],
    ))
