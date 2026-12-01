// ─── Token 估算兜底 ─────────────────────────────────────────
// 仅在后端没有返回真实 usage（演示模式 / 错误回退）时使用。
// 规则：CJK 字符 ≈ 1 token，英文/数字 ≈ 0.25 token，空白与标点 ≈ 0.1 token。
// 这是粗估，只用于给用户一个量级参考，真实值以 API usage 为准。

export const DEFAULT_CONTEXT_WINDOW = 65536

export function estimateTokens(text: string): number {
    if (!text) return 0
    let tokens = 0
    for (const ch of text) {
        const code = ch.codePointAt(0) ?? 0
        if (code >= 0x4e00 && code <= 0x9fff) tokens += 1        // CJK 统一汉字
        else if (code >= 0x3040 && code <= 0x30ff) tokens += 1   // 日文假名
        else if (code >= 0xac00 && code <= 0xd7af) tokens += 1   // 韩文
        else if (/\s/.test(ch)) tokens += 0.1
        else if (/[A-Za-z0-9]/.test(ch)) tokens += 0.25
        else tokens += 0.3                                        // 标点 / 符号
    }
    return Math.ceil(tokens)
}

export function estimateConversation(messages: Array<{ role: string; content: string }>): number {
    let total = 0
    for (const m of messages) {
        // 每轮对话有约 4 token 的角色/分隔开销
        total += estimateTokens(m.content || '') + 4
    }
    return total
}
