"""技能路由与网页工具回归测试（纯离线，不依赖服务器和模型）。"""

import sys

import tools  # noqa: F401  触发工具与技能注册
from chat_service import resolve_skill
from skill_registry import skill_registry
from tools.web_browse import GITHUB_REPO_RE, _html_to_text


def check(name: str, condition: bool, detail: str = "") -> bool:
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))
    return condition


def main() -> int:
    passed = 0
    total = 0

    def expect(name: str, condition: bool, detail: str = "") -> None:
        nonlocal passed, total
        total += 1
        if check(name, condition, detail):
            passed += 1

    print("1. resolve_skill：带链接的问题自动升级 reader-skill")
    url_msg = "https://github.com/simplexai-labs/PolyStrata   这个讲什么"
    expect("显式 utility-skill + URL -> reader-skill", resolve_skill("utility-skill", url_msg) == "reader-skill")
    expect("显式 utility-skill + www 链接 -> reader-skill", resolve_skill("utility-skill", "看看 www.example.com") == "reader-skill")
    expect("显式 utility-skill + github 短链 -> reader-skill", resolve_skill("utility-skill", "github.com/simplexai-labs/PolyStrata 讲什么") == "reader-skill")
    expect("显式 utility-skill + 本地文件名 -> reader-skill", resolve_skill("utility-skill", "帮我读取 README.md") == "reader-skill")
    expect("自动识别：URL -> reader-skill", resolve_skill(None, url_msg) == "reader-skill")

    print("2. resolve_skill：普通问题不受影响")
    expect("天气问题保持 utility-skill", resolve_skill("utility-skill", "今天北京天气怎么样") == "utility-skill")
    expect("计算问题保持 utility-skill", resolve_skill("utility-skill", "1+1等于几") == "utility-skill")
    expect("docs:// 伪 URI 不触发 reader-skill", resolve_skill("utility-skill", "/tasklist @docs://versions/v0.1.0-controlled-tasklist-agent.md") == "utility-skill")
    expect("显式 reader-skill 保持不变", resolve_skill("reader-skill", "今天天气") == "reader-skill")

    print("2b. 自动模式（前端默认）：按消息内容选择技能")
    expect("auto + URL -> reader-skill", resolve_skill("auto", url_msg) == "reader-skill")
    expect("auto + 本地文件名 -> reader-skill", resolve_skill("auto", "帮我读取 README.md") == "reader-skill")
    expect("auto + 天气 -> utility-skill", resolve_skill("auto", "今天北京天气怎么样") == "utility-skill")
    expect("auto + 计算 -> utility-skill", resolve_skill("auto", "帮我算一下 12 乘以 34") == "utility-skill")
    expect("auto + 闲聊 -> utility-skill", resolve_skill("auto", "你好呀") == "utility-skill")
    expect("auto + docs 伪 URI -> utility-skill", resolve_skill("auto", "/tasklist @docs://versions/v0.1.0-controlled-tasklist-agent.md") == "utility-skill")
    expect("未知技能按自动处理", resolve_skill("unknown-skill", url_msg) == "reader-skill")

    print("3. 技能工具集：reader-skill 必须包含 web_browse")
    reader = skill_registry.get("reader-skill")
    utility = skill_registry.get("utility-skill")
    expect("reader-skill 含 web_browse", bool(reader and "web_browse" in reader.tool_names))
    expect("reader-skill 提示词要求链接走 web_browse", bool(reader and "web_browse" in reader.system_prompt))
    expect("utility-skill 不含 web_browse（说明必须升级技能）", bool(utility and "web_browse" not in utility.tool_names))

    print("4. web_browse：GitHub 链接解析与 HTML 清洗")
    match = GITHUB_REPO_RE.match("https://github.com/simplexai-labs/PolyStrata")
    expect("GitHub 仓库链接匹配", bool(match and match.group(1) == "simplexai-labs" and match.group(2) == "PolyStrata"))
    expect("带子路径也匹配", bool(GITHUB_REPO_RE.match("https://github.com/simplexai-labs/PolyStrata/tree/main/docs")))
    cleaned = _html_to_text("<html><head><style>x</style></head><body><nav>导航</nav><p>Hello &amp; 世界</p></body></html>")
    expect("清洗掉 nav/style 并反转义", "导航" not in cleaned and "Hello & 世界" in cleaned, cleaned)

    print(f"\n结果: {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
