import React, { useMemo } from 'react'
import type { ChatMessage } from '../types'

interface Props {
    messages: ChatMessage[]
    /** 当前视口中最靠上的那条提问（qIdx），-1 表示无 */
    activeIndex: number
    collapsed: boolean
    onToggleCollapse: () => void
    onJump: (msgIndex: number) => void
}

interface OutlineItem {
    /** 第几个提问，从 0 开始 */
    qIdx: number
    /** 在 messages 数组中的下标，用于定位滚动 */
    msgIndex: number
    summary: string
    full: string
    files: number
}

/** 把一条提问压成一句摘要：去掉代码块、链接、Markdown 标记 */
export function summarizeQuestion(text: string, max = 56): string {
    let s = (text || '')
        .replace(/```[\s\S]*?```/g, ' [代码] ')
        .replace(/!\[[^\]]*\]\([^)]*\)/g, ' ')
        .replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
        .replace(/`([^`]*)`/g, '$1')
        .replace(/^\s{0,3}(#{1,6}|>|[-*+])\s+/gm, '')
        .replace(/[*~|]+/g, ' ')
        .replace(/\s+/g, ' ')
        .trim()
    if (!s) return '（空提问）'
    return s.length > max ? s.slice(0, max).trimEnd() + '…' : s
}

const QuestionOutline: React.FC<Props> = ({ messages, activeIndex, collapsed, onToggleCollapse, onJump }) => {
    const items = useMemo<OutlineItem[]>(() => {
        const list: OutlineItem[] = []
        let q = 0
        messages.forEach((msg, i) => {
            if (msg.role !== 'user') return
            const raw = (msg.content || '').trim()
            list.push({
                qIdx: q++,
                msgIndex: i,
                summary: summarizeQuestion(raw),
                full: raw,
                files: msg.files?.length || 0,
            })
        })
        return list
    }, [messages])

    if (collapsed) {
        return (
            <aside className="qoutline-collapsed flex flex-col items-center gap-3 border-r border-[var(--cyan-border)] bg-transparent py-3">
                <button
                    className="flex h-8 w-8 items-center justify-center rounded-lg border border-[var(--cyan-border)] text-[var(--text-secondary)] transition-all hover:border-[var(--cyan-border-bright)] hover:text-[var(--cyan)]"
                    onClick={onToggleCollapse}
                    title="展开提问大纲"
                >
                    <svg fill="none" stroke="currentColor" viewBox="0 0 24 24" width="16" height="16">
                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 6h16M4 12h16M4 18h16" />
                    </svg>
                </button>
                <span className="text-[10px] text-[var(--text-muted)]" style={{ writingMode: 'vertical-rl' }}>
                    提问 {items.length > 0 ? `(${items.length})` : ''}
                </span>
            </aside>
        )
    }

    return (
        <aside className="qoutline flex flex-col border-r border-[var(--cyan-border)] bg-transparent">
            {/* 头部 */}
            <div className="flex items-center justify-between border-b border-[var(--cyan-border)] px-3 py-3">
                <div className="flex min-w-0 items-center gap-2">
                    <span className="truncate text-xs font-medium text-[var(--text-primary)]">提问大纲</span>
                    <span className="rounded-full border border-[var(--cyan-border)] px-1.5 py-0.5 text-[10px] text-[var(--text-muted)]">
                        {items.length}
                    </span>
                </div>
                <button
                    className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border border-transparent text-[var(--text-muted)] transition-all hover:border-[var(--cyan-border)] hover:text-[var(--cyan)]"
                    onClick={onToggleCollapse}
                    title="收起提问大纲"
                >
                    <svg fill="none" stroke="currentColor" viewBox="0 0 24 24" width="14" height="14">
                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M11 19l-7-7 7-7M18 19l-7-7 7-7" />
                    </svg>
                </button>
            </div>

            {/* 列表 */}
            <div className="flex-1 overflow-y-auto px-2 py-2" style={{ scrollbarWidth: 'thin' }}>
                {items.length === 0 ? (
                    <div className="mt-10 flex flex-col items-center gap-2 px-2 text-center">
                        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24" width="26" height="26" className="text-[var(--text-muted)] opacity-50">
                            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01" />
                        </svg>
                        <div className="text-[11px] leading-5 text-[var(--text-muted)]">
                            还没有提问
                            <br />
                            每次提问都会在这里生成一条摘要
                        </div>
                    </div>
                ) : (
                    <div className="qoutline-list">
                        {items.map((item) => {
                            const active = item.qIdx === activeIndex
                            return (
                                <button
                                    key={item.qIdx}
                                    type="button"
                                    className={`qoutline-item${active ? ' is-active' : ''}`}
                                    onClick={() => onJump(item.msgIndex)}
                                    title={item.full.slice(0, 300)}
                                >
                                    <span className="qoutline-index">{item.qIdx + 1}</span>
                                    <span className="qoutline-body">
                                        <span className="qoutline-text">{item.summary}</span>
                                        {item.files > 0 && <span className="qoutline-meta">📄 {item.files} 个附件</span>}
                                    </span>
                                </button>
                            )
                        })}
                    </div>
                )}
            </div>
        </aside>
    )
}

export default QuestionOutline
