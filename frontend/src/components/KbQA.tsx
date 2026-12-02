import React, { useState, useEffect, useRef, useCallback } from 'react'

/**
 * KbQA — 知识库对话式问答界面
 *
 * 与 KnowledgeBase.tsx 里的简易问答卡片不同, 这里是一套完整的对话界面:
 * 多轮消息流、逐条答案带门控标识与引用溯源、会话内历史、一键清空。
 *
 * 支持四种模式:
 *   - 标准框架   POST /api/kb/ask       (混合检索 + 四层门控)
 *   - LangChain  POST /api/kb/lc/ask    (LangChain + Chroma 备用链路)
 *   - 双引擎对比  POST /api/kb/compare   (同一问题并发跑两条链路, 展示性能对比)
 *   - 智能路由   POST /api/kb/ask mode=auto (知识库优先; 门控拒答自动转 Web 搜索兜底, C-RAG)
 */

type EngineMode = 'primary' | 'langchain' | 'compare' | 'auto'

interface KBDoc {
    docId: string
    title: string
    sourceType: string
    chunkCount: number
    charCount: number
}

interface Citation {
    index: number
    docId: string
    docTitle: string
    chunkIndex: number
    text: string
    score: number
}

interface WebSource {
    index: number
    title: string
    url: string
    snippet: string
    excerpt: string
}

interface WebFallback {
    tried: boolean
    enabled?: boolean
    error?: string
    reason?: string
}

interface QAResponse {
    answer: string
    grounded: boolean
    reason: string
    gate: string
    topScore: number
    citations: Citation[]
    source?: 'kb' | 'web'
    sources?: WebSource[]
    kbGate?: string
    kbReason?: string
    kbTopScore?: number
    webFallback?: WebFallback
    elapsedMs?: number
    retrievalMs?: number
    llmMs?: number
    /** 拒答时的可操作提示: 库里有哪些文档、可以怎么问 */
    hints?: {
        emptyKb?: boolean
        documents?: { title: string; chunks: number }[]
        suggestions?: string[]
    }
}

interface LCResponse {
    engine: string
    available: boolean
    answer: string
    grounded: boolean
    reason: string
    gate: string
    topScore?: number
    sources: Citation[]
    elapsedMs?: number
    retrievalMs?: number
    llmMs?: number
}

interface CompareResponse {
    question: string
    primary: QAResponse
    langchain: LCResponse
    faster: string
}

interface Turn {
    id: number
    question: string
    mode: EngineMode
    result: QAResponse | null
    compare: CompareResponse | null
    error: string
    loading: boolean
    ts: number
}

interface Props {
    sessionId: string
}

const GATE_LABEL: Record<string, string> = {
    G1: '未检索到相关内容',
    G2: '相关度过低',
    G3: '证据不足以回答',
    G4: '答案缺少出处',
    PASS: '有依据',
    WEB: '来自网络检索',
    'WEB-FAIL': '网络检索未果',
}

const ENGINE_OPTIONS: { key: EngineMode; label: string }[] = [
    { key: 'primary', label: '标准框架' },
    { key: 'langchain', label: 'LangChain' },
    { key: 'compare', label: '双引擎对比' },
    { key: 'auto', label: '智能路由' },
]

const SUGGESTIONS = [
    '知识库里有哪些文档？',
    '这个系统的端口是多少？',
    '文档里提到的部署方式是什么？',
]

/** LangChain 响应 → 标准响应结构 (sources → citations), 统一渲染 */
const normalizeLC = (lc: LCResponse): QAResponse => ({
    answer: lc.answer,
    grounded: lc.grounded,
    reason: lc.reason,
    gate: lc.gate,
    topScore: lc.topScore ?? 0,
    citations: lc.sources || [],
    elapsedMs: lc.elapsedMs,
    retrievalMs: lc.retrievalMs,
    llmMs: lc.llmMs,
})

const KbQA: React.FC<Props> = ({ sessionId }) => {
    const [turns, setTurns] = useState<Turn[]>([])
    const [input, setInput] = useState('')
    const [asking, setAsking] = useState(false)
    const [docs, setDocs] = useState<KBDoc[]>([])
    const [stats, setStats] = useState<{ documents: number; chunks: number } | null>(null)
    const [mode, setMode] = useState<EngineMode>('primary')
    const [lcChunks, setLcChunks] = useState<number | null>(null)
    const [syncing, setSyncing] = useState(false)
    const [syncMsg, setSyncMsg] = useState('')
    const [foreignCount, setForeignCount] = useState(0)
    const [adopting, setAdopting] = useState(false)
    const turnIdRef = useRef(0)
    const listRef = useRef<HTMLDivElement>(null)

    // 加载知识库概况
    const loadOverview = useCallback(async () => {
        try {
            const resp = await fetch('/api/kb/documents')
            const data = await resp.json()
            const all: KBDoc[] = data.documents || []
            // 只统计属于当前 session 的文档
            const mine = all.filter((d: any) =>
                !d.namespace || d.namespace === `kb:${sessionId}`
            )
            // 其他会话的文档 (可跨会话导入)
            const foreign = all.filter((d: any) =>
                d.namespace && d.namespace !== `kb:${sessionId}` &&
                !d.namespace.includes('smoke') && !d.namespace.includes('test')
            )
            setDocs(mine)
            setForeignCount(foreign.length)
            setStats({ documents: mine.length, chunks: mine.reduce((s, d) => s + d.chunkCount, 0) })
        } catch { /* ignore */ }
    }, [sessionId])

    // LangChain 索引概况 (仅非 primary 模式需要)
    const loadLcStatus = useCallback(async () => {
        try {
            const resp = await fetch(`/api/kb/lc/status?session_id=${encodeURIComponent(sessionId)}`)
            if (!resp.ok) { setLcChunks(null); return }
            const data = await resp.json()
            setLcChunks(typeof data.chunks === 'number' ? data.chunks : null)
        } catch { setLcChunks(null) }
    }, [sessionId])

    useEffect(() => {
        loadOverview()
    }, [loadOverview])

    useEffect(() => {
        if (mode === 'langchain' || mode === 'compare') loadLcStatus()
    }, [mode, loadLcStatus])

    // 新消息滚到底
    useEffect(() => {
        if (listRef.current) {
            listRef.current.scrollTop = listRef.current.scrollHeight
        }
    }, [turns])

    const ask = async (question: string) => {
        const q = question.trim()
        if (!q || !sessionId || asking) return

        const id = ++turnIdRef.current
        const turn: Turn = { id, question: q, mode, result: null, compare: null, error: '', loading: true, ts: Date.now() }
        setTurns(prev => [...prev, turn])
        setInput('')
        setAsking(true)

        try {
            if (mode === 'compare') {
                const resp = await fetch('/api/kb/compare', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ sessionId, question: q }),
                })
                const data = await resp.json()
                setTurns(prev => prev.map(t =>
                    t.id === id
                        ? { ...t, loading: false, compare: resp.ok ? (data as CompareResponse) : null, error: resp.ok ? '' : (data.error || '对比失败') }
                        : t
                ))
            } else if (mode === 'langchain') {
                const resp = await fetch('/api/kb/lc/ask', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ sessionId, question: q }),
                })
                const data = await resp.json()
                setTurns(prev => prev.map(t =>
                    t.id === id
                        ? { ...t, loading: false, result: resp.ok ? normalizeLC(data as LCResponse) : null, error: resp.ok ? '' : (data.error || '问答失败') }
                        : t
                ))
            } else {
                // primary / auto 都走 /api/kb/ask; auto 附带 mode 让服务端做 KB→Web 路由
                const resp = await fetch('/api/kb/ask', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        sessionId, question: q,
                        ...(mode === 'auto' ? { mode: 'auto' as const } : {}),
                    }),
                })
                const data = await resp.json()
                setTurns(prev => prev.map(t =>
                    t.id === id
                        ? { ...t, loading: false, result: resp.ok ? (data as QAResponse) : null, error: resp.ok ? '' : (data.error || '问答失败') }
                        : t
                ))
            }
        } catch {
            setTurns(prev => prev.map(t =>
                t.id === id ? { ...t, loading: false, error: '网络错误' } : t
            ))
        } finally {
            setAsking(false)
        }
    }

    /** 把主框架当前 session 的文档一键同步进 LangChain 索引 */
    const syncToLangChain = async () => {
        if (syncing) return
        setSyncing(true)
        setSyncMsg('')
        try {
            const resp = await fetch('/api/kb/lc/import', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ sessionId }),
            })
            const data = await resp.json()
            if (resp.ok) {
                setSyncMsg(`已同步 ${data.importedDocs} 个文档 (${data.chunks} 片段)`)
                loadLcStatus()
            } else {
                setSyncMsg(data.error || '同步失败')
            }
        } catch {
            setSyncMsg('网络错误')
        } finally {
            setSyncing(false)
            setTimeout(() => setSyncMsg(''), 5000)
        }
    }

    /** 把其他会话的文档导入当前会话知识库 */
    const adoptDocs = async () => {
        if (adopting) return
        setAdopting(true)
        try {
            const resp = await fetch('/api/kb/adopt', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ sessionId }),
            })
            const data = await resp.json()
            if (resp.ok) {
                await loadOverview()
                if (mode !== 'primary') await syncToLangChain()
            }
        } catch { /* ignore */ }
        finally { setAdopting(false) }
    }

    const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault()
            ask(input)
        }
    }

    const clearAll = () => {
        if (turns.length === 0) return
        if (confirm('清空当前问答记录？')) setTurns([])
    }

    return (
        <div className="kbqa-page">
            {/* 顶部概况栏 */}
            <div className="kbqa-topbar">
                <div className="kbqa-topbar-left">
                    <h2 className="kbqa-title">知识库问答</h2>
                    <span className="kbqa-subtitle">只依据知识库内容作答，无依据时明确告知不存在</span>
                </div>
                <div className="kbqa-topbar-right">
                    {stats && (
                        <div className="kbqa-stats">
                            <span className="kbqa-stat"><b>{stats.documents}</b> 文档</span>
                            <span className="kbqa-stat"><b>{stats.chunks}</b> 片段</span>
                            {mode !== 'primary' && lcChunks !== null && (
                                <span className="kbqa-stat lc"><b>{lcChunks}</b> LC片段</span>
                            )}
                        </div>
                    )}
                    {foreignCount > 0 && (
                        <button
                            className="kbqa-adopt-btn"
                            onClick={adoptDocs}
                            disabled={adopting || asking}
                            title="把其他会话知识库里的文档导入当前会话"
                        >
                            {adopting ? '导入中...' : `导入其他会话文档 (${foreignCount})`}
                        </button>
                    )}
                    <button className="kbqa-clear-btn" onClick={clearAll} disabled={turns.length === 0}>
                        清空记录
                    </button>
                </div>
            </div>

            {/* 引擎切换栏 */}
            <div className="kbqa-engine-bar">
                <div className="kbqa-engine-tabs">
                    {ENGINE_OPTIONS.map(opt => (
                        <button
                            key={opt.key}
                            className={`kbqa-engine-tab${mode === opt.key ? ' active' : ''}`}
                            onClick={() => setMode(opt.key)}
                            disabled={asking}
                        >
                            {opt.label}
                        </button>
                    ))}
                </div>
                {(mode === 'langchain' || mode === 'compare') && (
                    <div className="kbqa-engine-actions">
                        {syncMsg && <span className="kbqa-sync-msg">{syncMsg}</span>}
                        <button
                            className="kbqa-sync-btn"
                            onClick={syncToLangChain}
                            disabled={syncing || asking}
                        >
                            {syncing ? '同步中...' : '同步文档到 LangChain'}
                        </button>
                    </div>
                )}
            </div>

            {/* 消息流 */}
            <div className="kbqa-list" ref={listRef}>
                {turns.length === 0 ? (
                    <div className="kbqa-empty">
                        <div className="kbqa-empty-icon">Q</div>
                        <div className="kbqa-empty-title">向知识库提问</div>
                        <div className="kbqa-empty-desc">
                            {docs.length === 0
                                ? foreignCount > 0
                                    ? `当前会话的知识库是空的，但发现其他会话有 ${foreignCount} 个文档。点击右上角「导入其他会话文档」即可在本会话直接提问。`
                                    : '知识库还是空的，请先到「知识库」页面上传文档'
                                : mode === 'compare'
                                    ? '同一问题将并发发给标准框架与 LangChain，并对比耗时'
                                    : mode === 'auto'
                                        ? '知识库优先作答；知识库无依据时自动转向网络搜索，网络答案会明确标注「来自网络」'
                                        : '答案只会来自知识库内容；找不到依据时会直接告知不存在'}
                        </div>
                        {docs.length === 0 && foreignCount > 0 && (
                            <button className="kbqa-adopt-btn" onClick={adoptDocs} disabled={adopting}>
                                {adopting ? '导入中...' : `导入其他会话的 ${foreignCount} 个文档`}
                            </button>
                        )}
                        {docs.length > 0 && (
                            <div className="kbqa-suggestions">
                                {SUGGESTIONS.map((s, i) => (
                                    <button key={i} className="kbqa-suggestion" onClick={() => ask(s)}>
                                        {s}
                                    </button>
                                ))}
                            </div>
                        )}
                    </div>
                ) : (
                    turns.map(turn => (
                        <div key={turn.id} className="kbqa-turn">
                            {/* 用户问题 */}
                            <div className="kbqa-question-row">
                                <div className="kbqa-question-bubble">{turn.question}</div>
                            </div>

                            {/* 助手回答 */}
                            <div className="kbqa-answer-row">
                                {turn.loading ? (
                                    <LoadingIndicator
                                        label={turn.mode === 'compare' ? '双引擎检索中' : '检索知识库中'}
                                    />
                                ) : turn.error ? (
                                    <div className="kbqa-answer-card error">
                                        <div className="kbqa-answer-status">
                                            <span className="kbqa-badge err">请求失败</span>
                                        </div>
                                        <div className="kbqa-answer-text">{turn.error}</div>
                                    </div>
                                ) : turn.mode === 'compare' && turn.compare ? (
                                    <CompareResultView compare={turn.compare} onAsk={ask} />
                                ) : turn.result ? (
                                    <AnswerCard result={turn.result} onAsk={ask} />
                                ) : null}
                            </div>
                        </div>
                    ))
                )}
            </div>

            {/* 输入区 */}
            <div className="kbqa-inputbar">
                <textarea
                    className="kbqa-input"
                    placeholder="输入问题，Enter 发送，Shift+Enter 换行"
                    value={input}
                    onChange={e => setInput(e.target.value)}
                    onKeyDown={handleKeyDown}
                    rows={1}
                    disabled={asking}
                />
                <button
                    className="kbqa-send-btn"
                    onClick={() => ask(input)}
                    disabled={asking || !input.trim()}
                >
                    {asking ? '思考中' : '提问'}
                </button>
            </div>
        </div>
    )
}

/** 耗时徽标: 总耗时 / 检索 / LLM */
const TimingBadge: React.FC<{ r: QAResponse }> = ({ r }) => {
    if (typeof r.elapsedMs !== 'number') return null
    const parts = [`总 ${r.elapsedMs}ms`]
    if (typeof r.retrievalMs === 'number') parts.push(`检索 ${r.retrievalMs}ms`)
    if (typeof r.llmMs === 'number') parts.push(`LLM ${r.llmMs}ms`)
    return <span className="kbqa-timing">{parts.join(' · ')}</span>
}

/** 答案复制按钮: 复制答案文本到剪贴板, 成功后短暂反馈 */
const CopyButton: React.FC<{ text: string }> = ({ text }) => {
    const [copied, setCopied] = useState(false)
    const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

    useEffect(() => () => {
        if (timerRef.current) clearTimeout(timerRef.current)
    }, [])

    const copy = async () => {
        try {
            await navigator.clipboard.writeText(text)
            setCopied(true)
            if (timerRef.current) clearTimeout(timerRef.current)
            timerRef.current = setTimeout(() => setCopied(false), 2000)
        } catch { /* 剪贴板不可用时静默 */ }
    }

    return (
        <button
            className={`kbqa-copy-btn${copied ? ' copied' : ''}`}
            onClick={copy}
            title={copied ? '已复制到剪贴板' : '复制答案文本'}
        >
            {copied ? (
                <svg className="h-3 w-3" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" /></svg>
            ) : (
                <svg className="h-3 w-3" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z" /></svg>
            )}
            <span>{copied ? '已复制' : '复制'}</span>
        </button>
    )
}

/** 单引擎答案卡片 (标准框架 / LangChain / 智能路由-web 共用) */
const AnswerCard: React.FC<{ result: QAResponse; engineLabel?: string; winner?: boolean; onAsk?: (q: string) => void }> = ({ result, engineLabel, winner, onAsk }) => {
    const isWeb = result.source === 'web'
    const hints = result.hints
    const hasHints = !!hints && ((hints.documents?.length ?? 0) > 0 || (hints.suggestions?.length ?? 0) > 0)
    return (
        <div className={`kbqa-answer-card ${result.grounded ? (isWeb ? 'web' : 'ok') : 'no'}${winner ? ' winner' : ''}`}>
            <div className="kbqa-answer-status">
                {engineLabel && <span className="kbqa-engine-badge">{engineLabel}</span>}
                {winner && <span className="kbqa-badge win">更快</span>}
                {isWeb ? (
                    <span className="kbqa-badge web">来自网络</span>
                ) : (
                    <span className={`kbqa-badge ${result.grounded ? 'ok' : 'no'}`}>
                        {result.grounded ? '有依据' : '不存在'}
                    </span>
                )}
                <span className="kbqa-meta">
                    {isWeb
                        ? `知识库未命中 (${GATE_LABEL[result.kbGate || ''] || result.kbGate || '-'})，已转向网络搜索`
                        : result.grounded
                            ? `匹配度 ${result.topScore.toFixed(3)}`
                            : (GATE_LABEL[result.gate] || result.gate)}
                </span>
                <TimingBadge r={result} />
            </div>
            <div className="kbqa-answer-text">{result.answer}</div>
            <div className="kbqa-answer-actions">
                <CopyButton text={result.answer} />
            </div>
            {!result.grounded && <div className="kbqa-answer-reason">{result.reason}</div>}
            {!result.grounded && hasHints && (
                <div className="kbqa-hint-box">
                    {hints?.emptyKb ? (
                        <div className="kbqa-hint-text">
                            知识库还是空的 —— 先到「知识库」页上传文档，再来提问。
                        </div>
                    ) : (
                        <>
                            <div className="kbqa-hint-text">
                                当前知识库有 {hints?.documents?.length ?? 0} 个文档：
                                {(hints?.documents || []).map(d => `《${d.title}》`).join('、')}
                            </div>
                            {(hints?.suggestions?.length ?? 0) > 0 && (
                                <div className="kbqa-hint-suggestions">
                                    {(hints?.suggestions || []).map((s, i) => (
                                        <button
                                            key={i}
                                            className="kbqa-suggestion"
                                            onClick={() => onAsk?.(s)}
                                            disabled={!onAsk}
                                        >{s}</button>
                                    ))}
                                </div>
                            )}
                        </>
                    )}
                </div>
            )}
            {!result.grounded && result.webFallback?.tried && result.webFallback.error && (
                <div className="kbqa-answer-reason web">
                    已尝试网络检索兜底，但未能成功：{result.webFallback.error}
                </div>
            )}
            {!result.grounded && result.webFallback && !result.webFallback.tried && (
                <div className="kbqa-answer-reason web">网络兜底未启用 (RAG_WEB_FALLBACK=0)</div>
            )}
            {result.citations.length > 0 && (
                <div className="kbqa-citations">
                    <div className="kbqa-citations-label">引用来源</div>
                    {result.citations.map(c => (
                        <div key={c.index} className="kbqa-citation">
                            <div className="kbqa-citation-head">
                                <span className="kbqa-citation-idx">[{c.index}]</span>
                                <span className="kbqa-citation-doc">{c.docTitle}</span>
                                <span className="kbqa-citation-chunk">片段 {c.chunkIndex + 1}</span>
                                <span className="kbqa-citation-score">{c.score.toFixed(3)}</span>
                            </div>
                            <div className="kbqa-citation-text">{c.text}</div>
                        </div>
                    ))}
                </div>
            )}
            {isWeb && (result.sources?.length ?? 0) > 0 && (
                <div className="kbqa-web-sources">
                    <div className="kbqa-citations-label">网络来源 (非知识库)</div>
                    {(result.sources || []).map(s => (
                        <a key={s.index} className="kbqa-web-source" href={s.url} target="_blank" rel="noopener noreferrer">
                            <div className="kbqa-web-source-head">
                                <span className="kbqa-citation-idx">[{s.index}]</span>
                                <span className="kbqa-web-source-title">{s.title}</span>
                            </div>
                            {(s.snippet || s.excerpt) && (
                                <div className="kbqa-citation-text">{s.snippet || s.excerpt}</div>
                            )}
                        </a>
                    ))}
                </div>
            )}
        </div>
    )
}

/** 加载指示器: 超过 2 秒显示等待计时, 避免 LLM 慢时误以为卡死 */
const LoadingIndicator: React.FC<{ label: string }> = ({ label }) => {
    const [sec, setSec] = useState(0)
    useEffect(() => {
        const t = setInterval(() => setSec(s => s + 1), 1000)
        return () => clearInterval(t)
    }, [])
    return (
        <div className="kbqa-loading">
            <span className="kbqa-dot" />
            <span className="kbqa-dot" />
            <span className="kbqa-dot" />
            <span className="kbqa-loading-text">{label}{sec > 2 ? ` 已等待 ${sec}s...` : ''}</span>
        </div>
    )
}

/** 双引擎对比视图: 左右并排 + 胜者高亮 */
const CompareResultView: React.FC<{ compare: CompareResponse; onAsk?: (q: string) => void }> = ({ compare, onAsk }) => {
    const p = compare.primary
    const l = normalizeLC(compare.langchain)
    const diff = (typeof p.elapsedMs === 'number' && typeof l.elapsedMs === 'number')
        ? Math.abs(p.elapsedMs - l.elapsedMs) : null
    return (
        <div className="kbqa-compare">
            <div className="kbqa-compare-summary">
                {compare.faster === 'tie' && diff !== null && (
                    <span>两引擎耗时接近 (相差 {diff}ms)</span>
                )}
                {compare.faster === 'primary' && diff !== null && (
                    <span>标准框架更快，领先 {diff}ms</span>
                )}
                {compare.faster === 'langchain' && diff !== null && (
                    <span>LangChain 更快，领先 {diff}ms</span>
                )}
                {!compare.faster && <span>对比完成</span>}
            </div>
            <div className="kbqa-compare-grid">
                <AnswerCard result={p} engineLabel="标准框架" winner={compare.faster === 'primary'} onAsk={onAsk} />
                <AnswerCard result={l} engineLabel="LangChain" winner={compare.faster === 'langchain'} onAsk={onAsk} />
            </div>
        </div>
    )
}

export default KbQA
