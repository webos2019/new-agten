import React, { useEffect, useMemo, useRef, useState } from 'react'
import type { ChatMessage, ChatBlock } from '../types'
import { useChatAutoScroll } from '../hooks/useChatAutoScroll'
import { splitViz } from '../lib/vizScript'
import VizBoard from './VizBoard'

interface Props {
    messages: ChatMessage[]
    isStreaming: boolean
    streamingText: string
    streamingBlocks: ChatBlock[]
    error: string | null
    mode: string
    onSendText?: (text: string) => void
    onFeedback?: (kind: 'thumbs_up' | 'thumbs_down', messageIndex: number) => void
    onRouteFeedback?: (messageIndex: number) => void
    /** 视口中最靠上的一条提问变化时通知外部（用于大纲高亮） */
    onActiveQuestionChange?: (qIdx: number) => void
    /** 外部点击提问大纲 → 滚动定位到对应消息 */
    jumpTo?: { msgIndex: number; nonce: number } | null
}

// ─── Markdown render ─────────────────────────────────
function renderMarkdown(content: string): string {
    if (!content) return ''
    if (typeof (window as any).marked !== 'undefined') {
        ;(window as any).marked.setOptions({ breaks: true, gfm: true })
        let html = (window as any).marked.parse(content)
        const div = document.createElement('div')
        div.innerHTML = html
        div.querySelectorAll('pre code').forEach((block: any) => {
            if (typeof (window as any).hljs !== 'undefined') try { (window as any).hljs.highlightElement(block) } catch { /* skip */ }
        })
        div.querySelectorAll('pre').forEach((pre: any) => {
            const code = pre.querySelector('code')
            if (!code) return
            const wrapper = document.createElement('div')
            wrapper.className = 'code-block-wrapper'
            const header = document.createElement('div')
            header.className = 'code-block-header'
            const lang = code.className.match(/language-(\w+)/)
            header.innerHTML = '<span>' + (lang ? lang[1] : 'text') + '</span>'
            const copyBtn = document.createElement('button')
            copyBtn.className = 'code-block-copy'
            copyBtn.textContent = '📋 复制'
            copyBtn.onclick = () => { navigator.clipboard.writeText(code.textContent).then(() => { copyBtn.textContent = '✓ 已复制'; setTimeout(() => { copyBtn.textContent = '📋 复制' }, 2000) }) }
            header.appendChild(copyBtn)
            pre.parentNode.insertBefore(wrapper, pre)
            wrapper.appendChild(header)
            wrapper.appendChild(pre)
        })
        return div.innerHTML
    }
    return escapeHtml(content)
}

function escapeHtml(text: string): string {
    if (!text) return ''
    const div = document.createElement('div')
    div.textContent = String(text)
    return div.innerHTML
}

// ─── Text with inline viz blocks ─────────────────────
// 把回复里的 ```viz ... ``` 代码块渲染成手绘白板图，其余仍是 Markdown。
// 流式输出时未闭合的代码块不会被识别，显示完整后自动成图。
// autoPlay：最新一条回复的白板自动开始画，历史消息保持静止。
function renderTextWithViz(content: string, streaming: boolean, autoPlay = false): React.ReactNode {
    const { segments } = splitViz(content || '')
    if (segments.length === 0) return null
    const nodes: React.ReactNode[] = []
    segments.forEach((seg, i) => {
        if (seg.kind === 'viz') {
            nodes.push(<VizBoard key={'viz-' + i} script={seg.script} autoPlay={autoPlay} />)
        } else if (seg.text.trim()) {
            nodes.push(
                <div key={'txt-' + i} className="text-block" dangerouslySetInnerHTML={{ __html: renderMarkdown(seg.text) }} />
            )
        }
    })
    // 流式期间：末尾若有未闭合的 ```viz，给个提示，避免用户以为卡住
    if (streaming && /```viz\s*$/.test(content || '')) {
        nodes.push(<div key="viz-pending" className="viz-pending">🎨 正在绘制可视化…</div>)
    }
    return <>{nodes}</>
}

// ─── Drawcast 预览确认卡片 ─────────────────────────────
function DrawcastPreviewCard(props: {
    previewUrl: string
    warnings: string
    steps: number
    onConfirm: () => void
    onAdjust: () => void
    disabled?: boolean
}) {
    return (
        <div className="tool-result-block drawcast-preview-block">
            <div className="tool-result-header flex items-center justify-between">
                <span className="tool-result-label">🎨 白板布局预览</span>
                <span className="tool-result-badge success">{props.steps} 步</span>
            </div>
            <div className="drawcast-preview-img-wrap">
                <img className="drawcast-preview-img" src={props.previewUrl} alt="白板布局预览" />
            </div>
            {props.warnings && (
                <pre className="drawcast-preview-warnings">{props.warnings}</pre>
            )}
            <div className="drawcast-preview-actions">
                <button className="drawcast-btn drawcast-btn-confirm" onClick={props.onConfirm} disabled={props.disabled}>
                    确认开画
                </button>
                <button className="drawcast-btn drawcast-btn-adjust" onClick={props.onAdjust} disabled={props.disabled}>
                    让 AI 调整布局
                </button>
            </div>
        </div>
    )
}

// ─── Structured block render ─────────────────────────
function renderBlock(block: ChatBlock, key: number, streaming = false, onSendText?: (t: string) => void, autoPlayViz = false): React.ReactNode {
    switch (block.type) {
        case 'reasoning':
            return (
                <div key={key} className="my-2 overflow-hidden rounded-xl border border-amber-200 bg-amber-50/80">
                    <details className="group" open>
                        <summary className="flex cursor-pointer items-center gap-2 px-3 py-2 text-xs font-medium text-amber-700">⚡ 推理过程 <span className="ml-auto text-amber-500">点击展开/收起</span></summary>
                        <div className="border-t border-amber-200/50 px-3 py-2 text-xs leading-relaxed text-amber-800" dangerouslySetInnerHTML={{ __html: renderMarkdown(block.content || '') }} />
                    </details>
                </div>
            )
        case 'tool_call': {
            const argsStr = block.toolArgs ? Object.entries(block.toolArgs).map(([k, v]) => k + '=' + v).join(', ') : ''
            return (
                <div key={key} className="tool-call-block">
                    <div className="tool-call-header flex items-center justify-between">
                        <span className="tool-call-name">🔧 {escapeHtml(block.toolName || '')}</span>
                        <span className="tool-result-badge success">执行中</span>
                    </div>
                    {argsStr && (
                        <div className="tool-call-args">
                            <div className="tool-call-args-label">输入</div>
                            <div className="tool-call-args-value">{escapeHtml(argsStr)}</div>
                        </div>
                    )}
                </div>
            )
        }
        case 'tool_result': {
            let displayResult = block.toolResult || ''
            let isError = false
            let weatherData: any = null
            let videoUrl: string | null = null
            let drawcastPreview: any = null
            try {
                const parsed = JSON.parse(displayResult)
                if (parsed.error) { displayResult = parsed.error; isError = true }
                else if (parsed.city && parsed.temperature !== undefined) weatherData = parsed
                else if (parsed.video) videoUrl = parsed.video
                else if (parsed.stage === 'preview' && parsed.preview) drawcastPreview = parsed
            } catch { /* not JSON */ }

            if (drawcastPreview) {
                return (
                    <DrawcastPreviewCard
                        key={key}
                        previewUrl={drawcastPreview.preview}
                        warnings={drawcastPreview.warnings || ''}
                        steps={drawcastPreview.steps || 0}
                        disabled={streaming}
                        onConfirm={() => onSendText?.('✅ 布局没问题，按这个脚本开画（把 scriptPath 原样传回 drawcast 工具即可）')}
                        onAdjust={() => onSendText?.('布局有问题，请调整元素坐标和重叠后重新生成预览')}
                    />
                )
            }

            if (videoUrl) {
                return (
                    <div key={key} className="tool-result-block" style={{ borderColor: '#bbf7d0', background: 'rgba(240,253,244,0.5)' }}>
                        <div className="tool-result-header flex items-center justify-between">
                            <span className="tool-result-label" style={{ color: '#22c55e' }}>🎬 白板视频</span>
                            <span className="tool-result-badge success">✓ 已生成</span>
                        </div>
                        <video className="drawcast-video" src={videoUrl} controls autoPlay muted loop preload="metadata" />
                    </div>
                )
            }

            if (weatherData) {
                const rows: React.ReactNode[] = []
                if (weatherData.city) rows.push(<div key="city" className="weather-row"><span className="weather-label">城市</span><span className="weather-value">{weatherData.city}</span></div>)
                if (weatherData.weather) rows.push(<div key="w" className="weather-row"><span className="weather-label">天气</span><span className="weather-value">{weatherData.weather}</span></div>)
                if (weatherData.temperature != null) rows.push(<div key="t" className="weather-row"><span className="weather-label">温度</span><span className="weather-value">{weatherData.temperature}°C</span></div>)
                if (weatherData.humidity) rows.push(<div key="h" className="weather-row"><span className="weather-label">湿度</span><span className="weather-value">{weatherData.humidity}%</span></div>)
                return (
                    <div key={key} className="tool-result-block">
                        <div className="tool-result-header flex items-center justify-between"><span className="tool-result-label">天气结果</span></div>
                        <div className="weather-result">{rows}</div>
                    </div>
                )
            }

            const success = !isError && block.isValid !== false
            return (
                <div key={key} className="tool-result-block" style={isError ? { borderColor: '#fecaca', background: 'rgba(254,242,242,0.5)' } : success ? { borderColor: '#bbf7d0', background: 'rgba(240,253,244,0.5)' } : {}}>
                    <div className="tool-result-header flex items-center justify-between">
                        <span className="tool-result-label" style={isError ? { color: '#ef4444' } : success ? { color: '#22c55e' } : {}}>结果</span>
                        <span className={`tool-result-badge ${isError ? 'error' : 'success'}`}>{isError ? '✗ 失败' : '✓ 成功'}</span>
                    </div>
                    <div className="tool-result-content" style={isError ? { color: '#dc2626' } : {}}>
                        <pre>{escapeHtml(displayResult)}</pre>
                    </div>
                </div>
            )
        }
        case 'resource_start':
            return (
                <div key={key} className="resource-block">
                    <div className="resource-header flex items-center justify-between">
                        <span className="resource-name">📖 {escapeHtml(block.resourceName || '')}</span>
                        <span className="tool-result-badge success">读取中</span>
                    </div>
                </div>
            )
        case 'resource_end':
            return (
                <div key={key} className="resource-block" style={{ borderColor: '#c7d2fe', background: '#fff' }}>
                    <div className="resource-header" style={{ borderColor: '#e0e7ff' }}>
                        <span style={{ color: '#6366f1' }}>资源内容</span>
                        <span className="tool-result-badge success">✓ 已读取</span>
                    </div>
                    <div className="resource-content">
                        <pre>{escapeHtml(block.content || '')}</pre>
                        {block.isTruncated && <div className="mt-2 text-[10px] text-gray-500">内容已截断</div>}
                    </div>
                </div>
            )
        case 'resource_error':
            return (
                <div key={key} className="tool-result-block" style={{ borderColor: '#fecaca', background: 'rgba(254,242,242,0.5)' }}>
                    <div className="tool-result-header" style={{ borderColor: '#fecaca' }}>
                        <span className="tool-result-label" style={{ color: '#ef4444' }}>读取失败</span>
                        <span className="tool-result-badge error">✗ 错误</span>
                    </div>
                    <div className="tool-result-content" style={{ color: '#dc2626' }}>
                        <pre>{escapeHtml(block.content || '')}</pre>
                    </div>
                </div>
            )
        case 'agent_step': {
            const stepIcon = block.status === 'success' ? '✓' : block.status === 'error' ? '✗' : block.status === 'pending' ? '⟳' : '•'
            const stepColor = block.status === 'success' ? 'var(--green-ok)' : block.status === 'error' ? 'var(--red-err)' : 'var(--cyan)'
            return (
                <div key={key} className="agent-step-block">
                    <div className="agent-step-header flex items-center gap-2">
                        <span className="agent-step-icon" style={{ color: stepColor }}>{stepIcon}</span>
                        <span className="agent-step-title">{block.title || block.actionType || 'Agent 步骤'}</span>
                        {block.durationMs != null && (
                            <span className="agent-step-duration">{block.durationMs}ms</span>
                        )}
                        {block.status === 'pending' && (
                            <span className="agent-step-badge pending">执行中</span>
                        )}
                        {block.status === 'success' && (
                            <span className="agent-step-badge success">完成</span>
                        )}
                        {block.status === 'error' && (
                            <span className="agent-step-badge error">失败</span>
                        )}
                    </div>
                    {block.summary && (
                        <div className="agent-step-summary">{block.summary}</div>
                    )}
                </div>
            )
        }
        case 'text':
            return <div key={key}>{renderTextWithViz(block.content || '', streaming, autoPlayViz)}</div>
        default:
            return null
    }
}

// ─── Message render ───────────────────────────────────
function renderMessage(msg: ChatMessage, index: number, isStreaming: boolean, sText: string | undefined, sBlocks: ChatBlock[] | undefined, onSendText?: (t: string) => void, autoPlayViz = false, qIdx?: number, onFeedback?: (kind: 'thumbs_up' | 'thumbs_down', messageIndex: number) => void, onRouteFeedback?: (messageIndex: number) => void): React.ReactNode {
    const isUser = msg.role === 'user'
    if (msg.role === 'system') return null

    const allBlocks = isStreaming ? (sBlocks || []) : (msg.blocks || [])
    const textContent = isStreaming && sText !== undefined ? sText : msg.content
    const avatarClass = isUser ? 'user' : 'ai'
    const avatarText = isUser ? 'U' : 'AI'

    let content: React.ReactNode
    if (isUser) {
        let filesHtml: React.ReactNode = null
        if (msg.files && msg.files.length > 0) {
            filesHtml = (
                <div className="mb-2 flex flex-wrap gap-1.5">
                    {msg.files.map((f, i) => (
                        <span key={i} className="inline-flex items-center gap-1 rounded-md bg-black/5 px-2 py-0.5 text-xs">📄 {f.name}</span>
                    ))}
                </div>
            )
        }
        content = (
            <div className="user-bubble">
                {filesHtml}
                <div>{textContent || ''}</div>
            </div>
        )
    } else {
        let inner: React.ReactNode
        if (allBlocks.length > 0) {
            inner = allBlocks.map((b, i) => renderBlock(b, i, isStreaming, onSendText, autoPlayViz))
        } else {
            inner = renderTextWithViz(textContent || '', isStreaming, autoPlayViz)
        }
        if (isStreaming) {
            inner = <>{inner}<span className="streaming-cursor" /></>
        }
        content = <div className="ai-bubble">{inner}</div>
    }

    return (
        <div
            key={index}
            id={'msg-' + index}
            data-q-idx={qIdx === undefined ? undefined : qIdx}
            className={`msg-row flex mb-6 ${isUser ? 'user justify-end' : 'assistant justify-start'}`}
        >
            <div className="msg-wrapper flex w-full max-w-[90%] gap-3">
                <div className={`avatar ${avatarClass}`}>{avatarText}</div>
                <div className="msg-content min-w-0 flex-1">{content}{!isUser && !isStreaming && <div className="mt-2 flex gap-2 text-xs"><button className="rounded border px-2 py-1 opacity-70 hover:opacity-100" onClick={() => onFeedback?.('thumbs_up', index)} aria-label="赞同回答">赞</button><button className="rounded border px-2 py-1 opacity-70 hover:opacity-100" onClick={() => onFeedback?.('thumbs_down', index)} aria-label="不满意回答">踩</button><button className="rounded border px-2 py-1 opacity-70 hover:opacity-100" onClick={() => onRouteFeedback?.(index)} aria-label="纠正路由">路由错误</button></div>}</div>
            </div>
        </div>
    )
}

// ─── ChatBody ─────────────────────────────────────────
const ChatBody: React.FC<Props> = ({ messages, isStreaming, streamingText, streamingBlocks, error, mode, onSendText, onFeedback, onRouteFeedback, onActiveQuestionChange, jumpTo }) => {
    const isEmpty = messages.length === 0 && !isStreaming

    const { scrollContainerRef, showScrollToBottom, bottomSpacing, scrollToBottom } = useChatAutoScroll({
        isActive: isStreaming,
        dependency: messages.length + streamingBlocks.length,
    })

    // ─── 提问 → 消息下标映射（大纲跳转 / 高亮用）──────────
    const qIndexByMsg = useMemo(() => {
        const map: Record<number, number> = {}
        let q = 0
        messages.forEach((m, i) => {
            if (m.role === 'user') map[i] = q++
        })
        return map
    }, [messages])

    // ─── 滚动时计算当前提问（取视口顶部附近最近的一条）──
    const activeCbRef = useRef(onActiveQuestionChange)
    useEffect(() => { activeCbRef.current = onActiveQuestionChange }, [onActiveQuestionChange])

    useEffect(() => {
        const el = scrollContainerRef.current
        if (!el) return
        let raf = 0
        const compute = () => {
            raf = 0
            const rows = el.querySelectorAll<HTMLElement>('[data-q-idx]')
            if (rows.length === 0) { activeCbRef.current?.(-1); return }
            const top = el.getBoundingClientRect().top
            let active = 0
            rows.forEach((row) => {
                const r = row.getBoundingClientRect()
                if (r.top - top <= 96) active = Number(row.dataset.qIdx)
            })
            activeCbRef.current?.(active)
        }
        const onScroll = () => {
            if (raf) return
            raf = requestAnimationFrame(compute)
        }
        el.addEventListener('scroll', onScroll, { passive: true })
        const t = window.setTimeout(compute, 60)
        return () => {
            el.removeEventListener('scroll', onScroll)
            window.clearTimeout(t)
            if (raf) cancelAnimationFrame(raf)
        }
    }, [scrollContainerRef, messages.length, isStreaming])

    // ─── 点击大纲 → 滚动定位并闪一下 ──────────────────
    useEffect(() => {
        if (!jumpTo) return
        const el = document.getElementById('msg-' + jumpTo.msgIndex)
        const sc = scrollContainerRef.current
        if (!el || !sc) return
        // 分栏布局下 scrollIntoView 定位不准：按容器坐标自己算
        const top = el.getBoundingClientRect().top - sc.getBoundingClientRect().top + sc.scrollTop
        sc.scrollTo({ top: Math.max(0, top - 24), behavior: 'smooth' })
        el.classList.add('msg-flash')
        const t = window.setTimeout(() => el.classList.remove('msg-flash'), 1400)
        return () => window.clearTimeout(t)
    }, [jumpTo, scrollContainerRef])

    // ─── 消息区宽度自适应：过窄时退回单栏 ─────────────
    const flowWrapRef = useRef<HTMLDivElement | null>(null)
    const [wrapWidth, setWrapWidth] = useState(0)
    const hasMessages = messages.length > 0
    useEffect(() => {
        const el = flowWrapRef.current
        if (!el) return
        setWrapWidth(el.clientWidth)
        if (typeof ResizeObserver === 'undefined') return
        const ro = new ResizeObserver((entries) => {
            const w = entries[0]?.contentRect?.width
            if (typeof w === 'number') setWrapWidth(w)
        })
        ro.observe(el)
        return () => ro.disconnect()
    }, [hasMessages])
    const narrow = wrapWidth > 0 && wrapWidth < 620

    // Feature cards
    const utilityFeatures = [
        { title: '数学计算', desc: '精确计算数学表达式' },
        { title: '日期时间', desc: '获取当前时间和日期' },
        { title: '单位换算', desc: '长度、重量、温度转换' },
        { title: '/ 斜杠命令', desc: '输入 / 调出命令菜单快速操作' },
    ]
    const readerFeatures = [
        { title: '目录列表', desc: '查看项目根目录文件' },
        { title: '文件读取', desc: '读取项目根目录下文本文件' },
        { title: '实时天气', desc: '查询指定城市实时天气' },
        { title: '@ 引用系统', desc: '输入 @ 引用工具、文件或上下文' },
    ]
    const features = mode === 'utility-skill' ? utilityFeatures : readerFeatures

    if (isEmpty) {
        return (
            <div className="flex-1 overflow-y-auto min-w-0" ref={scrollContainerRef}>
                <div className="mx-auto w-full max-w-2xl px-3 py-4 sm:px-4 sm:py-6">
                    <div className="empty-state flex min-h-[40vh] flex-col items-center justify-center text-center py-4 sm:py-6">
                        <div className="empty-icon-container mb-4 flex h-12 w-12 items-center justify-center rounded-xl sm:h-14 sm:w-14">
                            <svg className="empty-icon h-6 w-6 sm:h-7 sm:w-7" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M12 2L2 7l10 5 10-5-10-5z" />
                                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M2 17l10 5 10-5" />
                                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M2 12l10 5 10-5" />
                            </svg>
                        </div>
                        <h2 className="empty-title mb-2 text-xl font-bold sm:text-2xl">{mode === 'utility-skill' ? '实用工具助手' : '文件与天气助手'}</h2>
                        <p className="empty-desc mb-4 max-w-[16rem] text-xs leading-relaxed sm:mb-6 sm:max-w-xs sm:text-sm">
                            {mode === 'utility-skill'
                                ? '输入 / 查看命令菜单，@ 引用工具。支持数学计算、日期查询、单位换算等工具调用。'
                                : '输入 / 引用工具，@ 引用上下文。支持读取本地文件、查询实时天气、获取地理位置。'}
                        </p>
                        <div className="mx-auto grid w-full max-w-lg grid-cols-1 gap-2 sm:grid-cols-2">
                            {features.map((f, i) => (
                                <div key={i} className="feature-card">
                                    <div className="flex items-center gap-2">
                                        <div className={`feature-icon-container flex h-6 w-6 shrink-0 items-center justify-center rounded ${mode === 'reader-skill' ? 'feature-icon-purple' : ''}`}>
                                            <svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.8} d="M13 10V3L4 14h7v7l9-11h-7z" /></svg>
                                        </div>
                                        <h3 className="feature-title">{f.title}</h3>
                                    </div>
                                    <p className="feature-desc mt-1">{f.desc}</p>
                                </div>
                            ))}
                        </div>
                        <div className="info-box mt-4 flex items-center gap-2 rounded-lg px-4 py-2 sm:mt-6 sm:px-5 sm:py-2.5">
                            <svg className="info-icon h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" /></svg>
                            支持流式错误自动恢复，始终保障服务可用
                        </div>
                    </div>
                </div>
            </div>
        )
    }

    // 流式光标必须挂在提问「下方」的新回复上。
    // 流式期间 assistant 尚未 push（流结束才加入），末尾仍是 user——
    // 若从后往前找任意 assistant，会误挂到提问上方那条旧回复。
    const lastMsg = messages[messages.length - 1]
    const lastAssistantIndex = lastMsg && lastMsg.role === 'assistant' ? messages.length - 1 : -1

    return (
        <div className="relative flex min-h-0 flex-1 flex-col">
        <div className="flex-1 overflow-y-auto min-w-0" ref={scrollContainerRef}>
            <div className="w-full px-4 py-4 sm:px-6 sm:py-6" style={{ paddingBottom: `${bottomSpacing}px` }}>
                <div className={`msgs-flow-wrap${narrow ? ' is-narrow' : ''}`} ref={flowWrapRef}>
                <div className="msgs-flow">
                    {messages.map((msg, i) => {
                        const isLastAssistant = i === lastAssistantIndex && msg.role === 'assistant'
                        const showStreaming = isStreaming && isLastAssistant
                        // 只有最新一条回复的白板自动播放，历史消息保持静态
                        const autoPlayViz = i === messages.length - 1 && msg.role === 'assistant'
                        return renderMessage(msg, i, showStreaming, showStreaming ? streamingText : undefined, showStreaming ? streamingBlocks : undefined, onSendText, autoPlayViz, qIndexByMsg[i], onFeedback, onRouteFeedback)
                    })}
                    {isStreaming && lastAssistantIndex < 0 && renderMessage({ role: 'assistant', content: '' }, messages.length, true, streamingText, streamingBlocks, onSendText, true, undefined, onFeedback)}
                    {error && (
                        <div className="error-container">
                            <div className="error-content flex items-start gap-3">
                                <svg className="error-icon mt-0.5 h-4 w-4 flex-shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8v4m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" /></svg>
                                <div className="error-text flex-1">
                                    <p className="error-title font-medium mb-1">出错了</p>
                                    <p className="error-msg">{error}</p>
                                </div>
                            </div>
                        </div>
                    )}
                </div>
                </div>
            </div>
        </div>
        {/* 双栏之间的通高分割线 */}
        {!narrow && <div className="msgs-divider" aria-hidden="true" />}
        {showScrollToBottom && (
            <button className="scroll-to-bottom-btn" onClick={scrollToBottom}>
                <svg fill="none" stroke="currentColor" viewBox="0 0 24 24" style={{ width: '1rem', height: '1rem' }}><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 14l-7 7m0 0l-7-7m7 7V3" /></svg>
                <span>回到底部</span>
            </button>
        )}
        </div>
    )
}

export default ChatBody
