import React, { useState, useMemo } from 'react'
import type { ChatBlock, ChatMessage } from '../types'

interface Props {
    messages: ChatMessage[]
    isStreaming: boolean
    streamingBlocks: ChatBlock[]
    streamingText: string
    onDemo: () => void
}

// ─── 节点类型配置 ─────────────────────────────────────

interface NodeConfig {
    icon: string
    label: string
    color: string
    bgColor: string
    borderColor: string
    textColor: string
}

const NODE_CONFIG: Record<string, NodeConfig> = {
    reasoning: {
        icon: '💭',
        label: '推理',
        color: '#d97706',
        bgColor: 'rgba(254,243,199,0.5)',
        borderColor: '#fcd34d',
        textColor: '#92400e',
    },
    tool_call: {
        icon: '🔧',
        label: '工具调用',
        color: '#0891b2',
        bgColor: 'rgba(207,250,254,0.5)',
        borderColor: '#67e8f9',
        textColor: '#155e75',
    },
    tool_result: {
        icon: '📊',
        label: '工具结果',
        color: '#16a34a',
        bgColor: 'rgba(220,252,231,0.5)',
        borderColor: '#86efac',
        textColor: '#166534',
    },
    agent_step: {
        icon: '🚀',
        label: 'Agent 步骤',
        color: '#7c3aed',
        bgColor: 'rgba(237,233,254,0.5)',
        borderColor: '#c4b5fd',
        textColor: '#5b21b6',
    },
    resource: {
        icon: '📖',
        label: '资源',
        color: '#4f46e5',
        bgColor: 'rgba(224,231,255,0.5)',
        borderColor: '#a5b4fc',
        textColor: '#3730a3',
    },
    text: {
        icon: '💬',
        label: '回答',
        color: '#2563eb',
        bgColor: 'rgba(219,234,254,0.5)',
        borderColor: '#93c5fd',
        textColor: '#1e40af',
    },
    user: {
        icon: '👤',
        label: '用户',
        color: '#6b7280',
        bgColor: 'rgba(243,244,246,0.5)',
        borderColor: '#d1d5db',
        textColor: '#374151',
    },
}

// ─── 链路节点 ─────────────────────────────────────────

interface TraceNode {
    id: number
    type: string
    label: string
    content: string
    detail?: string
    meta?: string
    status?: string
    durationMs?: number
}

// ─── Markdown 渲染 ────────────────────────────────────

function renderMarkdown(content: string): string {
    if (!content) return ''
    if (typeof (window as any).marked !== 'undefined') {
        ;(window as any).marked.setOptions({ breaks: true, gfm: true })
        return (window as any).marked.parse(content)
    }
    return content.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

function escapeHtml(text: string): string {
    if (!text) return ''
    const div = document.createElement('div')
    div.textContent = String(text)
    return div.innerHTML
}

// ─── 构建链路节点 ─────────────────────────────────────

function buildTraceNodes(blocks: ChatBlock[], streamingText: string): TraceNode[] {
    const nodes: TraceNode[] = []
    let nodeId = 0

    // 合并连续的 reasoning 块
    let reasoningBuffer = ''
    let reasoningStart = 0

    const flushReasoning = () => {
        if (reasoningBuffer.trim()) {
            nodes.push({
                id: nodeId++,
                type: 'reasoning',
                label: '推理',
                content: reasoningBuffer.trim(),
            })
        }
        reasoningBuffer = ''
    }

    for (let i = 0; i < blocks.length; i++) {
        const b = blocks[i]

        if (b.type === 'reasoning') {
            if (reasoningBuffer === '' && reasoningStart === 0) reasoningStart = i
            reasoningBuffer += (b.content || '')
            continue
        }

        // 非 reasoning 块，先 flush reasoning
        flushReasoning()

        if (b.type === 'tool_call') {
            const argsStr = b.toolArgs ? Object.entries(b.toolArgs).map(([k, v]) => `${k}: ${v}`).join(', ') : ''
            nodes.push({
                id: nodeId++,
                type: 'tool_call',
                label: b.toolName || '工具',
                content: argsStr,
                detail: argsStr,
            })
        } else if (b.type === 'tool_result') {
            let resultPreview = b.toolResult || ''
            let isError = false
            try {
                const parsed = JSON.parse(resultPreview)
                if (parsed.error) { resultPreview = parsed.error; isError = true }
                else resultPreview = JSON.stringify(parsed, null, 0).slice(0, 200)
            } catch { /* keep raw */ }
            nodes.push({
                id: nodeId++,
                type: 'tool_result',
                label: b.toolName || '结果',
                content: resultPreview.slice(0, 120),
                detail: resultPreview,
                meta: isError ? '失败' : undefined,
            })
        } else if (b.type === 'agent_step') {
            const statusIcon = b.status === 'success' ? '✓' : b.status === 'error' ? '✗' : b.status === 'pending' ? '⟳' : '•'
            nodes.push({
                id: nodeId++,
                type: 'agent_step',
                label: b.title || b.actionType || '步骤',
                content: b.summary || '',
                meta: `${statusIcon} ${b.status || 'pending'}${b.durationMs ? ` · ${b.durationMs}ms` : ''}`,
                status: b.status,
                durationMs: b.durationMs,
            })
        } else if (b.type === 'resource_start' || b.type === 'resource_end' || b.type === 'resource_error') {
            nodes.push({
                id: nodeId++,
                type: 'resource',
                label: b.resourceName || '资源',
                content: b.type === 'resource_error' ? (b.content || '读取失败') : (b.content || '').slice(0, 120),
                detail: b.content || '',
                meta: b.type === 'resource_end' ? '✓ 已读取' : b.type === 'resource_error' ? '✗ 错误' : '读取中',
            })
        } else if (b.type === 'text') {
            nodes.push({
                id: nodeId++,
                type: 'text',
                label: '回答',
                content: b.content || '',
            })
        }
    }
    flushReasoning()

    // 流式文本追加到最后一个 text 节点，或新建
    if (streamingText.trim()) {
        const lastText = [...nodes].reverse().find(n => n.type === 'text')
        if (lastText) {
            lastText.content = streamingText
        } else {
            nodes.push({
                id: nodeId++,
                type: 'text',
                label: '回答',
                content: streamingText,
            })
        }
    }

    return nodes
}

// ─── 链路节点渲染 ─────────────────────────────────────

const TraceNodeView: React.FC<{ node: TraceNode; isLast: boolean }> = ({ node, isLast }) => {
    const [expanded, setExpanded] = useState(false)
    const cfg = NODE_CONFIG[node.type] || NODE_CONFIG.text

    const hasDetail = !!node.detail && node.detail !== node.content
    const isLong = node.content.length > 150

    return (
        <div className="trace-node" style={{ background: cfg.bgColor, borderColor: cfg.borderColor }}>
            {/* 连接线 */}
            {!isLast && (
                <div className="trace-connector" style={{ borderColor: cfg.borderColor }} />
            )}

            {/* 节点头部 */}
            <div
                className="trace-node-header"
                style={{ color: cfg.textColor }}
                onClick={() => hasDetail && setExpanded(!expanded)}
            >
                <span className="trace-node-icon">{cfg.icon}</span>
                <span className="trace-node-label" style={{ fontWeight: 600 }}>{node.label}</span>
                {node.meta && (
                    <span className="trace-node-meta" style={{ color: cfg.color }}>{node.meta}</span>
                )}
                {hasDetail && (
                    <span className="trace-node-expand" style={{ color: cfg.color }}>
                        {expanded ? '▲ 收起' : '▼ 展开'}
                    </span>
                )}
            </div>

            {/* 节点内容 */}
            <div className="trace-node-content" style={{ color: cfg.textColor }}>
                {node.type === 'text' ? (
                    <div dangerouslySetInnerHTML={{ __html: renderMarkdown(node.content) }} />
                ) : node.type === 'reasoning' ? (
                    <div className="trace-reasoning-text">{node.content}</div>
                ) : (
                    <div className={isLong ? 'trace-content-clamp' : ''} style={expanded ? {} : isLong ? { maxHeight: '60px', overflow: 'hidden' } : {}}>
                        {node.type === 'tool_call' ? (
                            <pre className="trace-pre">{node.content}</pre>
                        ) : node.type === 'tool_result' ? (
                            <pre className="trace-pre">{node.content}</pre>
                        ) : node.type === 'agent_step' ? (
                            <div className="trace-agent-summary">{node.content}</div>
                        ) : (
                            <pre className="trace-pre">{node.content}</pre>
                        )}
                    </div>
                )}
            </div>

            {/* 展开详情 */}
            {expanded && hasDetail && node.detail && (
                <div className="trace-node-detail" style={{ color: cfg.textColor }}>
                    <pre className="trace-pre">{node.detail}</pre>
                </div>
            )}
        </div>
    )
}

// ─── 空状态 ───────────────────────────────────────────

const EmptyState: React.FC = () => (
    <div className="trace-empty">
        <div className="trace-empty-icon">🔗</div>
        <h3 className="trace-empty-title">推理链路</h3>
        <p className="trace-empty-desc">
            在对话中发送消息后，这里会可视化展示 Agent 的完整推理链路：
            思考 → 调用工具 → 获取结果 → 再思考 → 最终回答
        </p>
        <div className="trace-empty-hints">
            <div className="trace-hint"><span>💭</span> 推理过程 — Agent 如何分析问题</div>
            <div className="trace-hint"><span>🔧</span> 工具调用 — 选择了什么工具、传了什么参数</div>
            <div className="trace-hint"><span>📊</span> 工具结果 — 执行返回了什么</div>
            <div className="trace-hint"><span>🚀</span> Agent 步骤 — 受控状态机的每个阶段</div>
            <div className="trace-hint"><span>💬</span> 最终回答 — 综合所有工具结果后的结论</div>
        </div>
    </div>
)

// ─── ReasoningTrace 主组件 ────────────────────────────

const ReasoningTrace: React.FC<Props> = ({ messages, isStreaming, streamingBlocks, streamingText, onDemo }) => {
    const lastAssistantBlocks = useMemo((): ChatBlock[] => {
        // 从消息历史取最后一条 assistant 的 blocks
        for (let i = messages.length - 1; i >= 0; i--) {
            const msg = messages[i]
            if (msg.role === 'assistant' && msg.blocks && msg.blocks.length > 0) {
                return msg.blocks
            }
        }
        return []
    }, [messages])

    const blocks: ChatBlock[] = isStreaming && streamingBlocks.length > 0 ? streamingBlocks : lastAssistantBlocks
    const nodes = useMemo(() => buildTraceNodes(blocks, isStreaming ? streamingText : ''), [blocks, streamingText, isStreaming])

    const hasUserInput = messages.some(m => m.role === 'user')
    const isEmpty = !isStreaming && nodes.length === 0 && !hasUserInput
    const [barCollapsed, setBarCollapsed] = useState(false)

    if (isEmpty) return <EmptyState />

    return (
        <div className="trace-container">
            {/* 浮动演示按钮 — 可收起 */}
            {!isStreaming && (
                <div className={`trace-floating-bar ${barCollapsed ? 'collapsed' : ''}`}>
                    {barCollapsed ? (
                        <button className="demo-btn trace-demo-btn trace-bar-expand" onClick={() => setBarCollapsed(false)}>
                            <svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 5l7 7-7 7" /></svg>
                            展开演示
                        </button>
                    ) : (
                        <div className="trace-bar-inner">
                            <button className="demo-btn trace-demo-btn" onClick={onDemo}>
                                🎬 演示推理链路
                            </button>
                            <button className="trace-bar-collapse" onClick={() => setBarCollapsed(true)} title="收起">
                                <svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" /></svg>
                            </button>
                        </div>
                    )}
                </div>
            )}
            {/* 用户输入节点 */}
            {messages.filter(m => m.role === 'user').map((msg, i) => {
                const isLastUser = i === messages.filter(m => m.role === 'user').length - 1
                return (
                    <div key={`user-${i}`} className="trace-node" style={{ background: NODE_CONFIG.user.bgColor, borderColor: NODE_CONFIG.user.borderColor }}>
                        {!isLastUser && <div className="trace-connector" style={{ borderColor: NODE_CONFIG.user.borderColor }} />}
                        <div className="trace-node-header" style={{ color: NODE_CONFIG.user.textColor }}>
                            <span className="trace-node-icon">{NODE_CONFIG.user.icon}</span>
                            <span className="trace-node-label" style={{ fontWeight: 600 }}>用户输入</span>
                        </div>
                        <div className="trace-node-content" style={{ color: NODE_CONFIG.user.textColor }}>
                            <div>{msg.content}</div>
                            {msg.files && msg.files.length > 0 && (
                                <div className="trace-files">
                                    {msg.files.map((f, j) => (
                                        <span key={j} className="trace-file-chip">📄 {f.name}</span>
                                    ))}
                                </div>
                            )}
                        </div>
                    </div>
                )
            })}

            {/* 推理链路节点 */}
            {nodes.map((node, i) => (
                <TraceNodeView key={node.id} node={node} isLast={i === nodes.length - 1} />
            ))}

            {/* 流式光标 */}
            {isStreaming && <div className="trace-streaming-cursor" />}
        </div>
    )
}

export default ReasoningTrace
