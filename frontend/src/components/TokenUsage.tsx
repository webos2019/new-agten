import React from 'react'
import type { TokenUsage as TokenUsageData } from '../types'

interface Props {
    usage: TokenUsageData | null
}

function formatNum(n: number): string {
    if (n < 1000) return String(n)
    if (n < 1000000) return (n / 1000).toFixed(n < 10000 ? 1 : 0) + 'k'
    return (n / 1000000).toFixed(1) + 'M'
}

// 环形进度条：使用率越高颜色从青 → 琥珀 → 红
function usageColor(ratio: number): string {
    if (ratio < 0.5) return 'var(--cyan)'
    if (ratio < 0.8) return '#f59e0b'
    return 'var(--red-err)'
}

const TokenUsage: React.FC<Props> = ({ usage }) => {
    // 无数据时显示 0% 占位，保证条一直可见
    if (!usage) {
        return (
            <div className="token-usage" title="Token 使用率（尚未对话）" aria-label="Token 使用率 0%">
                <svg viewBox="0 0 32 32" className="token-usage-ring" width="32" height="32">
                    <circle cx="16" cy="16" r={13} className="token-usage-track" />
                </svg>
                <div className="token-usage-meta">
                    <span className="token-usage-value" style={{ color: 'var(--text-muted)' }}>0%</span>
                    <span className="token-usage-detail">0 / 64k</span>
                </div>
            </div>
        )
    }

    const ctx = usage.contextWindow || 65536
    const used = usage.totalTokens || 0
    const ratio = Math.min(used / ctx, 1)
    const percent = ratio * 100
    const color = usageColor(ratio)
    const R = 13
    const C = 2 * Math.PI * R
    const dash = C * ratio

    const prompt = usage.promptTokens || 0
    const completion = usage.completionTokens || 0
    const cached = usage.cachedTokens || 0
    const sourceLabel = usage.source === 'api' ? 'API 精确用量' : '文本估算'
    const title = [
        `Token 用量（${sourceLabel}）`,
        `输入 ${prompt.toLocaleString()} + 输出 ${completion.toLocaleString()} = ${used.toLocaleString()}`,
        cached ? `其中缓存命中 ${cached.toLocaleString()}` : '',
        `上下文窗口 ${ctx.toLocaleString()} · 已用 ${percent.toFixed(1)}%`,
        usage.calls ? `模型调用 ${usage.calls} 次` : '',
    ].filter(Boolean).join('\n')

    return (
        <div className="token-usage" title={title} aria-label={`Token 使用率 ${percent.toFixed(1)}%`}>
            <svg viewBox="0 0 32 32" className="token-usage-ring" width="32" height="32">
                <circle cx="16" cy="16" r={R} className="token-usage-track" />
                <circle
                    cx="16" cy="16" r={R}
                    className="token-usage-progress"
                    stroke={color}
                    strokeDasharray={`${dash} ${C - dash}`}
                />
            </svg>
            <div className="token-usage-meta">
                <span className="token-usage-value" style={{ color }}>{percent.toFixed(0)}%</span>
                <span className="token-usage-detail">{formatNum(used)} / {formatNum(ctx)}</span>
            </div>
        </div>
    )
}

export default TokenUsage
