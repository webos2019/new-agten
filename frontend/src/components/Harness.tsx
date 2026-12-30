import { useCallback, useEffect, useMemo, useState } from 'react'

type EventRow = { id: string; source: string; content: string; priority: number; status: string; created_at: number; processed_at?: number; result?: string; call_mode?: string }
type RunRow = { id: string; event_count: number; priority: number; status: string; result: string; model_calls: number; input_chars: number; created_at: number }
type ItemRow = { id: string; title: string; details: string; due_at: number | null; priority: number; status: string; memory_id?: string | null; memory_title?: string | null; source_event_id?: string | null; created_at: number; updated_at: number }
type MemoryRow = { id: string; kind: string; title: string; summary: string; details: string; source: string; source_event_id?: string | null; confirmed: number; created_at: number; updated_at: number }
type NotificationRow = { id: string; item_id: string; title: string; message: string; created_at: number; read_at?: number | null }
type CandidateRow = { id: string; event_id: string; kind: string; title: string; summary: string; details: string; due_at?: number | null; priority: number; created_at: number; event_source?: string; event_content?: string }
type TaskRow = { id: string; title: string; prompt: string; status: string; progress: number; current_step?: string; result?: string | null; error?: string | null; created_at: number }
type RuleRow = { id: string; instruction: string; action: string; keywords: string[]; sources: string[]; enabled: number; created_at: number; updated_at: number }
type GuidelineClue = { kind?: string; matter?: string; leaning?: string; seen?: number }
type Guideline = { version: number; specific: string[]; clues: GuidelineClue[] }
type ProactiveOutput = { id: string; event_id?: string | null; action: string; content: string; created_at: number; reviewed_at?: number | null; delivered_at?: number | null }
type WatchPath = { id: string; path: string; label: string; recursive: number; enabled: number; snapshot_json?: string; updated_at: number }
type DecisionRow = { id: string; event_id: string; action: string; reason: string; created_at: number }
type Snapshot = {
    queued: number; dailyCalls: number; dailyBudget: number; windowSeconds: number; queueLimit?: number; modelConfigured: boolean
    events: EventRow[]; runs: RunRow[]; items: ItemRow[]; memories: MemoryRow[]; notifications: NotificationRow[]
    decisions: DecisionRow[]; candidates: CandidateRow[]; tasks: TaskRow[]; rules: RuleRow[]
    guideline: Guideline; proactiveOutputs: ProactiveOutput[]; watchPaths: WatchPath[]
}

type TabKey = 'home' | 'memories' | 'tasks' | 'events' | 'rules' | 'watch'

const TABS: { key: TabKey; label: string }[] = [
    { key: 'home', label: '今日' },
    { key: 'memories', label: '记忆 Wiki' },
    { key: 'tasks', label: '后台任务' },
    { key: 'events', label: '事件与运行' },
    { key: 'rules', label: '动态规则' },
    { key: 'watch', label: '文件监听' },
]

const KINDS: Record<string, string> = { person: '人物', project: '项目', topic: '话题', meeting: '会议' }
const ACTIONS: Record<string, string> = { tell_now: '立即提醒', follow_up: '稍后跟进', silent: '保持安静' }
const PRIORITIES: Record<number, string> = { 3: '紧急', 2: '普通', 1: '低' }
const TASK_STATUS: Record<string, string> = { queued: '排队中', running: '运行中', completed: '已完成', failed: '失败', cancelled: '已停止', cancelling: '等待停止' }

const priorityLabel = (priority: number) => PRIORITIES[priority] || '普通'
const timeLabel = (seconds: number) => new Date(seconds * 1000).toLocaleTimeString()
const dateTimeLabel = (seconds?: number | null) => (seconds ? new Date(seconds * 1000).toLocaleString() : '未设置')
const toLocalInput = (seconds?: number | null) => {
    if (!seconds) return ''
    const d = new Date(seconds * 1000)
    return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}
const errorMessage = (error: unknown) => (error instanceof Error ? error.message : '请求失败')

async function api<T>(path: string, method = 'GET', body?: unknown): Promise<T> {
    const response = await fetch('/api/harness' + path, {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
    })
    const data = await response.json().catch(() => ({}))
    if (!response.ok) {
        const detail = (data as { detail?: unknown }).detail
        if (typeof detail === 'string') throw new Error(detail)
        if (detail && typeof detail === 'object' && 'message' in detail) throw new Error(String((detail as { message: unknown }).message))
        throw new Error((data as { error?: string }).error || '请求失败')
    }
    return data as T
}

export default function Harness() {
    const [snapshot, setSnapshot] = useState<Snapshot | null>(null)
    const [tab, setTab] = useState<TabKey>('home')
    const [message, setMessage] = useState('')

    // 事件投递
    const [source, setSource] = useState('chat')
    const [content, setContent] = useState('')
    const [priority, setPriority] = useState(2)
    const [sending, setSending] = useState(false)

    // 记忆表单
    const [memoryId, setMemoryId] = useState('')
    const [memoryKind, setMemoryKind] = useState('person')
    const [memoryTitle, setMemoryTitle] = useState('')
    const [memorySummary, setMemorySummary] = useState('')
    const [memoryDetails, setMemoryDetails] = useState('')
    const [memorySource, setMemorySource] = useState('用户确认')
    const [memoryConfirmed, setMemoryConfirmed] = useState(true)
    const [memoryFilter, setMemoryFilter] = useState('')
    const [memorySearch, setMemorySearch] = useState('')

    // 事项表单
    const [itemTitle, setItemTitle] = useState('')
    const [itemDetails, setItemDetails] = useState('')
    const [itemDue, setItemDue] = useState('')
    const [itemMemory, setItemMemory] = useState('')
    const [itemPriority, setItemPriority] = useState(2)

    // 后台任务表单
    const [taskTitle, setTaskTitle] = useState('')
    const [taskPrompt, setTaskPrompt] = useState('')
    const [taskType, setTaskType] = useState('memory_summary')

    // 规则表单
    const [ruleInstruction, setRuleInstruction] = useState('')
    const [parsedRule, setParsedRule] = useState<{ instruction: string; action: string; keywords: string[]; sources: string[] } | null>(null)
    const [parsedAction, setParsedAction] = useState('tell_now')
    const [parsedKeywords, setParsedKeywords] = useState('')

    // 文件监听表单
    const [watchPath, setWatchPath] = useState('')
    const [watchLabel, setWatchLabel] = useState('')
    const [watchRecursive, setWatchRecursive] = useState(false)

    // 主动提醒反馈
    const [feedbackDraft, setFeedbackDraft] = useState<Record<string, string>>({})

    const refresh = useCallback(async () => {
        try {
            setSnapshot(await api<Snapshot>('/status'))
        } catch { /* 下一轮刷新重试 */ }
    }, [])

    const lastEventSeq = useRef(0)
    useEffect(() => {
        void refresh()
        let reconnectTimer = 0
        let refreshTimer = 0
        let closed = false
        let source: EventSource | null = null
        const refreshSoon = () => {
            if (refreshTimer) return
            refreshTimer = window.setTimeout(() => {
                refreshTimer = 0
                void refresh()
            }, 120)
        }
        const connect = () => {
            if (closed) return
            source = new EventSource(`/api/events/stream?after=${lastEventSeq.current}`)
            source.onmessage = (event) => {
                lastEventSeq.current = Math.max(lastEventSeq.current, Number(event.lastEventId) || 0)
                try {
                    const update = JSON.parse(event.data) as { kind?: string; task_id?: string; progress?: number; message?: string; status?: string; title?: string; current_step?: string; result?: string; error?: string }
                    if (update.kind === 'task_progress' && update.task_id) {
                        setSnapshot(current => current ? { ...current, tasks: current.tasks.map(task => task.id === update.task_id ? { ...task, progress: update.progress ?? task.progress, status: update.status ? update.status.toLowerCase() : task.status, title: update.title ?? task.title, current_step: update.current_step ?? update.message ?? task.current_step, result: update.result ?? task.result, error: update.error ?? task.error } : task) } : current)
                        refreshSoon()
                    }
                } catch { /* ignore malformed event */ }
            }
            source.onerror = () => {
                source?.close()
                if (!closed) reconnectTimer = window.setTimeout(connect, 2000)
            }
        }
        connect()
        return () => {
            closed = true
            source?.close()
            window.clearTimeout(reconnectTimer)
            window.clearTimeout(refreshTimer)
        }
    }, [refresh])

    const run = useCallback(async (action: () => Promise<string | void>) => {
        try {
            const text = await action()
            if (text) setMessage(text)
            await refresh()
        } catch (error) {
            setMessage(errorMessage(error))
        }
    }, [refresh])

    const openItems = useMemo(() => snapshot?.items.filter(item => item.status === 'open') ?? [], [snapshot])
    const dueToday = useMemo(() => {
        const start = new Date(); start.setHours(0, 0, 0, 0)
        const end = start.getTime() / 1000 + 86400
        return openItems.filter(item => item.due_at && item.due_at < end).length
    }, [openItems])
    const pendingCandidates = snapshot?.candidates ?? []
    const pendingFeedback = (snapshot?.proactiveOutputs ?? []).filter(item => item.delivered_at && !item.reviewed_at)
    const unreadNotifications = (snapshot?.notifications ?? []).filter(item => !item.read_at)
    const visibleMemories = (snapshot?.memories ?? []).filter(memory => {
        if (memoryFilter && memory.kind !== memoryFilter) return false
        if (!memorySearch.trim()) return true
        const q = memorySearch.trim().toLowerCase()
        return `${memory.title} ${memory.summary} ${memory.details}`.toLowerCase().includes(q)
    })

    const submitEvent = () => run(async () => {
        if (!content.trim() || sending) return
        setSending(true)
        try {
            const data = await api<{ duplicate?: boolean; readyAfterSeconds?: number; queued?: number }>('/events', 'POST', { source, content: content.trim(), priority })
            if (data.duplicate) return '相同事件已存在，已抑制重复入队。'
            setContent('')
            return `事件已入队，等待最多 ${data.readyAfterSeconds} 秒合并。`
        } finally { setSending(false) }
    })

    const processNow = () => run(async () => {
        const data = await api<{ processed?: boolean; eventCount?: number; mode?: string; reason?: string }>('/process', 'POST', { force: true })
        if (data.processed) return `已处理 ${data.eventCount} 条事件（${data.mode}）。`
        if (data.reason === 'daily_model_budget_exhausted') return '每日模型调用预算已用完，任务仍保留在队列。'
        if (data.reason === 'processing_in_progress') return '已有批次正在处理，请稍后查看。'
        return '当前没有待处理事件。'
    })

    const submitMemory = () => run(async () => {
        if (!memoryTitle.trim()) return '请填写记忆标题。'
        const body = { kind: memoryKind, title: memoryTitle.trim(), summary: memorySummary.trim(), details: memoryDetails.trim(), source: memorySource.trim() || '用户确认', confirmed: memoryConfirmed }
        if (memoryId) await api(`/memories/${memoryId}`, 'PATCH', body)
        else await api('/memories', 'POST', body)
        setMemoryId(''); setMemoryKind('person'); setMemoryTitle(''); setMemorySummary(''); setMemoryDetails(''); setMemorySource('用户确认'); setMemoryConfirmed(true)
        return '记忆页面已保存。'
    })

    const editMemory = (memory: MemoryRow) => {
        setTab('memories')
        setMemoryId(memory.id); setMemoryKind(memory.kind); setMemoryTitle(memory.title); setMemorySummary(memory.summary)
        setMemoryDetails(memory.details); setMemorySource(memory.source); setMemoryConfirmed(!!memory.confirmed)
    }

    const submitItem = () => run(async () => {
        if (!itemTitle.trim()) return '请填写事项标题。'
        const due = itemDue ? new Date(itemDue).getTime() / 1000 : null
        await api('/items', 'POST', { title: itemTitle.trim(), details: itemDetails.trim(), due_at: due, priority: itemPriority, memory_id: itemMemory || null })
        setItemTitle(''); setItemDetails(''); setItemDue(''); setItemMemory('')
        return '事项已保存。'
    })

    const submitTask = () => run(async () => {
        if (!taskTitle.trim() || !taskPrompt.trim()) return '请填写任务名称和任务要求。'
        await api('/tasks', 'POST', { title: taskTitle.trim(), prompt: taskPrompt.trim(), task_type: taskType })
        setTaskTitle(''); setTaskPrompt('')
        return '任务已交给后台，前台可以继续使用。'
    })

    const parseRule = () => run(async () => {
        const instruction = ruleInstruction.trim()
        if (instruction.length < 3) return '规则描述至少 3 个字。'
        const result = await api<{ action: string; keywords: string[]; sources: string[] }>('/rules/parse', 'POST', { instruction })
        setParsedRule({ instruction, action: result.action, keywords: result.keywords, sources: result.sources })
        setParsedAction(result.action)
        setParsedKeywords(result.keywords.join('、'))
        return `识别为“${ACTIONS[result.action] || result.action}”，请检查后确认。`
    })

    const saveRule = () => run(async () => {
        if (!parsedRule) return
        const keywords = parsedKeywords.split(/[、,，]/).map(item => item.trim()).filter(Boolean)
        if (!keywords.length) return '触发关键词不能为空。'
        await api('/rules', 'POST', { instruction: parsedRule.instruction, action: parsedAction, keywords, sources: parsedRule.sources })
        setRuleInstruction(''); setParsedRule(null); setParsedKeywords('')
        return '规则已确认并启用。'
    })

    const submitFeedback = (outputId: string) => run(async () => {
        const reply = (feedbackDraft[outputId] || '').trim()
        if (!reply) return '请先填写反馈内容。'
        const result = await api<{ promoted?: boolean; version?: number }>('/proactive/feedback', 'POST', { output_id: outputId, reply })
        setFeedbackDraft(prev => ({ ...prev, [outputId]: '' }))
        return result.promoted ? `反馈已记录，提醒指南更新到 v${result.version}` : '反馈已记录，等待每日学习整理。'
    })

    const runLearning = () => run(async () => {
        const result = await api<{ status?: string; exchangeCount?: number; version?: number; error?: string }>('/learning/run', 'POST', {})
        if (result.status === 'no_feedback') return '没有待整理的提醒反馈。'
        if (result.status === 'completed') return `学习完成：${result.exchangeCount} 条反馈，指南更新到 v${result.version}。`
        return `学习失败：${result.error || '未知错误'}`
    })

    const submitWatch = () => run(async () => {
        if (!watchPath.trim()) return '请填写文件或目录路径。'
        await api('/watch-paths', 'POST', { path: watchPath.trim(), label: watchLabel.trim(), recursive: watchRecursive })
        setWatchPath(''); setWatchLabel(''); setWatchRecursive(false)
        return '监听已保存，后台会在检测到变化后生成事件。'
    })

    const confirmCandidate = (id: string, decision: 'confirm' | 'reject') => run(async () => {
        await api(`/candidates/${id}`, 'POST', { decision })
        return decision === 'confirm' ? '候选内容已写入。' : '候选内容已忽略。'
    })

    return <main className="harness-page">
        <div className="harness-heading">
            <div>
                <div className="harness-eyebrow">PERSONAL AGENT · 接力</div>
                <h2>Agent Harness</h2>
                <p>记住重要的人和事，提醒下一步；事件先整理，再按优先级唤醒模型。</p>
            </div>
            <button className="harness-primary" onClick={() => void processNow()}>立即处理队列</button>
        </div>

        <nav className="harness-tabs">
            {TABS.map(item => <button key={item.key} className={`harness-tab${tab === item.key ? ' active' : ''}`} onClick={() => setTab(item.key)}>{item.label}</button>)}
        </nav>

        {message && <div className="harness-notice">{message}</div>}

        {tab === 'home' && <>
            <section className="harness-stats">
                <article><span>未完成事项</span><strong>{openItems.length}</strong></article>
                <article><span>今日到期</span><strong>{dueToday}</strong></article>
                <article><span>记忆页面</span><strong>{snapshot?.memories.length ?? 0}</strong></article>
                <article><span>今日模型调用</span><strong>{snapshot ? `${snapshot.dailyCalls} / ${snapshot.dailyBudget}` : '—'}</strong></article>
            </section>

            {unreadNotifications.length > 0 && <section className="harness-card harness-notice-card">
                {unreadNotifications.map(item => <div key={item.id} className="harness-notice-row">
                    <span><b>{item.title}</b>：{item.message}</span>
                    <button className="harness-quiet" onClick={() => void run(async () => { await api(`/notifications/${item.id}/read`, 'POST'); })}>知道了</button>
                </div>)}
            </section>}

            {pendingCandidates.length > 0 && <section className="harness-card harness-notice-card">
                <div className="harness-card-title"><div><h3>候选内容待确认</h3><p>事件处理中识别到的人物、项目或潜在待办，确认后才会写入 Wiki 或正式事项。</p></div></div>
                <div className="harness-list">
                    {pendingCandidates.map(candidate => <article key={candidate.id} className="harness-item">
                        <div className="harness-item-meta">
                            <span className="harness-badge">{candidate.kind === 'followup' ? '候选事项' : KINDS[candidate.kind] || candidate.kind}</span>
                            <b>{candidate.title}</b>
                            <span className="harness-muted">来源：{candidate.event_source || '事件'}</span>
                        </div>
                        <p>{candidate.summary}</p>
                        <div className="harness-row">
                            <button className="harness-quiet" onClick={() => void confirmCandidate(candidate.id, 'confirm')}>确认写入</button>
                            <button className="harness-quiet" onClick={() => void confirmCandidate(candidate.id, 'reject')}>忽略</button>
                        </div>
                    </article>)}
                </div>
            </section>}

            <div className="harness-columns">
                <section className="harness-card">
                    <div className="harness-card-title"><div><h3>记下一件事</h3><p>可手工创建跟进；来源和关联记忆能回头核对。</p></div></div>
                    <label>事项标题<input value={itemTitle} onChange={event => setItemTitle(event.target.value)} maxLength={240} placeholder="例如：周五前把实习材料发给王老师" /></label>
                    <label>补充说明<textarea value={itemDetails} onChange={event => setItemDetails(event.target.value)} maxLength={12000} rows={3} placeholder="背景、下一步或需要确认的地方" /></label>
                    <div className="harness-grid-2">
                        <label>提醒时间<input type="datetime-local" value={itemDue} onChange={event => setItemDue(event.target.value)} /></label>
                        <label>优先级<select value={itemPriority} onChange={event => setItemPriority(Number(event.target.value))}>
                            <option value={3}>紧急</option><option value={2}>普通</option><option value={1}>低</option>
                        </select></label>
                    </div>
                    <label>关联记忆<select value={itemMemory} onChange={event => setItemMemory(event.target.value)}>
                        <option value="">暂不关联</option>
                        {(snapshot?.memories ?? []).map(memory => <option key={memory.id} value={memory.id}>{KINDS[memory.kind] || memory.kind} · {memory.title}</option>)}
                    </select></label>
                    <div className="harness-form-footer"><span>待办写入后会进入个人跟进列表。</span><button className="harness-primary" onClick={() => void submitItem()}>创建事项</button></div>
                    <hr className="harness-divider" />
                    <div className="harness-card-title"><div><h3>收集一段新信息</h3><p>事件先存来源；处理结果不会自动写成确定记忆。</p></div></div>
                    <div className="harness-grid-2">
                        <label>来源<input value={source} onChange={event => setSource(event.target.value)} maxLength={40} placeholder="chat / email / calendar" /></label>
                        <label>重要程度<select value={priority} onChange={event => setPriority(Number(event.target.value))}>
                            <option value={3}>紧急 · 优先处理</option><option value={2}>普通</option><option value={1}>低</option>
                        </select></label>
                    </div>
                    <label>事件内容<textarea value={content} onChange={event => setContent(event.target.value)} maxLength={12000} rows={3} placeholder="例如：项目评审会议改到明天下午三点，请整理相关材料。" /></label>
                    <div className="harness-form-footer"><span>{snapshot ? `队列 ${snapshot.queued} 条 · 合并窗口 ${snapshot.windowSeconds} 秒` : '连续事件会进入队列等待合并。'}</span><button className="harness-primary" disabled={sending || !content.trim()} onClick={() => void submitEvent()}>{sending ? '提交中…' : '放入事件队列'}</button></div>
                </section>

                <section className="harness-card">
                    <div className="harness-card-title"><div><h3>跟进事项</h3><p>到期会生成站内提醒；完成或延期由你确认。</p></div></div>
                    <div className="harness-list">
                        {openItems.length ? openItems.map(item => <article key={item.id} className="harness-item">
                            <div className="harness-item-meta">
                                <span className={`harness-priority p${item.priority}`}>{priorityLabel(item.priority)}</span>
                                <b>{item.title}</b>
                                <span className="harness-muted">{item.due_at ? `提醒 ${dateTimeLabel(item.due_at)}` : '无提醒时间'}</span>
                            </div>
                            {item.memory_title && <p>关联记忆：{item.memory_title}</p>}
                            {item.details && <p>{item.details}</p>}
                            <div className="harness-row">
                                <button className="harness-quiet" onClick={() => void run(async () => { await api(`/items/${item.id}`, 'PATCH', { status: 'done' }) })}>标记完成</button>
                                <button className="harness-quiet" onClick={() => void run(async () => { await api(`/items/${item.id}`, 'PATCH', { due_at: (item.due_at || Date.now() / 1000) + 86400 }) })}>延后一天</button>
                            </div>
                        </article>) : <div className="harness-empty">还没有待跟进事项。可以先建一条，或从消息中提取后再确认。</div>}
                    </div>
                </section>
            </div>

            <section className="harness-card">
                <div className="harness-card-title"><div><h3>主动提醒反馈</h3><p>告诉系统这条提醒是否合适，反馈会进入提醒指南学习。</p></div><span className="harness-muted">{pendingFeedback.length ? `${pendingFeedback.length} 条提醒待反馈` : '暂无待反馈提醒'}</span></div>
                <div className="harness-list">
                    {(snapshot?.proactiveOutputs ?? []).filter(item => item.delivered_at).map(output => <article key={output.id} className="harness-item">
                        <div className="harness-item-meta">
                            <span className="harness-badge">{ACTIONS[output.action] || output.action}</span>
                            <b>{output.content}</b>
                            <span className="harness-muted">{output.reviewed_at ? '已反馈' : '待反馈'} · {dateTimeLabel(output.created_at)}</span>
                        </div>
                        {!output.reviewed_at && <div className="harness-row">
                            <input className="harness-inline-input" value={feedbackDraft[output.id] || ''} maxLength={4000} placeholder="例如：这类消息以后直接提醒我 / 这类不用打扰我" onChange={event => setFeedbackDraft(prev => ({ ...prev, [output.id]: event.target.value }))} />
                            <button className="harness-quiet" onClick={() => void submitFeedback(output.id)}>提交反馈</button>
                        </div>}
                    </article>)}
                    {(snapshot?.proactiveOutputs ?? []).filter(item => item.delivered_at).length === 0 && <div className="harness-empty">还没有已送达的主动提醒。处理紧急事件或到期事项后会出现在这里。</div>}
                </div>
            </section>
        </>}

        {tab === 'memories' && <div className="harness-columns">
            <section className="harness-card">
                <div className="harness-card-title"><div><h3>{memoryId ? '编辑记忆页面' : '新增记忆页面'}</h3><p>保存稳定背景，供后续跟进关联检索。</p></div></div>
                <label>类型<select value={memoryKind} onChange={event => setMemoryKind(event.target.value)}>
                    {Object.entries(KINDS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                </select></label>
                <label>标题<input value={memoryTitle} onChange={event => setMemoryTitle(event.target.value)} maxLength={180} placeholder="例如：王老师" /></label>
                <label>摘要<input value={memorySummary} onChange={event => setMemorySummary(event.target.value)} maxLength={3000} placeholder="一句话说明关系或当前状态" /></label>
                <label>详细信息<textarea value={memoryDetails} onChange={event => setMemoryDetails(event.target.value)} maxLength={12000} rows={4} placeholder="背景、偏好、约定、进展……" /></label>
                <label>信息来源<input value={memorySource} onChange={event => setMemorySource(event.target.value)} maxLength={120} /></label>
                <label className="harness-checkbox"><input type="checkbox" checked={memoryConfirmed} onChange={event => setMemoryConfirmed(event.target.checked)} /> 已确认</label>
                <div className="harness-form-footer"><span>可随时编辑、确认或删除。</span><button className="harness-primary" onClick={() => void submitMemory()}>{memoryId ? '保存修改' : '保存记忆'}</button></div>
            </section>
            <section className="harness-card">
                <div className="harness-card-title"><div><h3>个人记忆 Wiki</h3><p>按更新时间排列，优先展示最近修改内容。</p></div></div>
                <div className="harness-toolbar">
                    <input value={memorySearch} onChange={event => setMemorySearch(event.target.value)} placeholder="搜索记忆" />
                    <select value={memoryFilter} onChange={event => setMemoryFilter(event.target.value)}>
                        <option value="">全部类型</option>
                        {Object.entries(KINDS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                    </select>
                </div>
                <div className="harness-list">
                    {visibleMemories.length ? visibleMemories.map(memory => <article key={memory.id} className="harness-item">
                        <div className="harness-item-meta">
                            <span className="harness-badge">{KINDS[memory.kind] || memory.kind}</span>
                            <b>{memory.title}</b>
                            <span className="harness-muted">{memory.confirmed ? '已确认' : '待确认'}</span>
                        </div>
                        {memory.summary && <p>{memory.summary}</p>}
                        {memory.details && <details><summary>详情 · {memory.source || '来源未填写'}</summary><div>{memory.details}</div></details>}
                        <div className="harness-row">
                            <button className="harness-quiet" onClick={() => editMemory(memory)}>编辑</button>
                            <button className="harness-quiet" onClick={() => void run(async () => { if (window.confirm('删除这条记忆页面？关联事项会保留，但解除关联。')) await api(`/memories/${memory.id}`, 'DELETE') })}>删除</button>
                        </div>
                    </article>) : <div className="harness-empty">还没有记忆页面。建议先新增一个人物或项目。</div>}
                </div>
            </section>
        </div>}

        {tab === 'tasks' && <div className="harness-columns">
            <section className="harness-card">
                <div className="harness-card-title"><div><h3>交给后台执行</h3><p>提交后立即返回工作台；任务独立读取本地记录并生成总结。</p></div></div>
                <label>任务名称<input value={taskTitle} onChange={event => setTaskTitle(event.target.value)} maxLength={180} placeholder="例如：整理本周项目进展" /></label>
                <label>任务要求<textarea value={taskPrompt} onChange={event => setTaskPrompt(event.target.value)} maxLength={12000} rows={4} placeholder="例如：根据项目记忆和最近事件，整理进展、风险和下一步" /></label>
                <label>任务类型<select value={taskType} onChange={event => setTaskType(event.target.value)}>
                    <option value="memory_summary">总结 Wiki、相关事件和待办</option>
                    <option value="event_digest">只整理事件与后续事项</option>
                </select></label>
                <div className="harness-form-footer"><span>可同时创建多个任务，互不阻塞。</span><button className="harness-primary" onClick={() => void submitTask()}>开始后台任务</button></div>
            </section>
            <section className="harness-card">
                <div className="harness-card-title"><div><h3>任务列表</h3><p>进度按检索与整理阶段更新，结果附带来源和关键词相关度。</p></div></div>
                <div className="harness-list">
                    {(snapshot?.tasks ?? []).length ? snapshot!.tasks.map(task => <article key={task.id} className="harness-item">
                        <div className="harness-item-meta">
                            <span className="harness-badge">{TASK_STATUS[task.status] || task.status}</span>
                            <b>{task.title}</b>
                            <span className="harness-muted">{task.progress}%</span>
                        </div>
                        <div className="harness-progress"><i style={{ width: `${task.progress}%` }} /></div>
                        {task.current_step && <p>{task.current_step}</p>}
                        {task.result && <details><summary>查看结果卡片</summary><div>{task.result}</div></details>}
                        {task.error && <p className="harness-error">{task.error}</p>}
                        {['queued', 'running'].includes(task.status) && <button className="harness-quiet" onClick={() => void run(async () => { await api(`/tasks/${task.id}/stop`, 'POST') })}>停止任务</button>}
                    </article>) : <div className="harness-empty">暂无后台任务。创建后会在这里显示实时进度。</div>}
                </div>
            </section>
        </div>}

        {tab === 'events' && <>
            <div className="harness-columns">
                <section className="harness-card">
                    <div className="harness-card-title"><div><h3>事件记录</h3><p>接收、去重、合并并处理的原始事件。</p></div><button className="harness-quiet" onClick={() => void refresh()}>刷新</button></div>
                    <div className="harness-list">
                        {(snapshot?.events ?? []).length ? snapshot!.events.map(event => <article key={event.id} className="harness-item">
                            <div className="harness-item-meta">
                                <span className={`harness-priority p${event.priority}`}>{priorityLabel(event.priority)}</span>
                                <b>{event.source}</b>
                                <span className="harness-muted">{event.status === 'queued' ? '排队中' : event.status === 'processing' ? '处理中' : event.status === 'processed' ? '已处理' : '失败'} · {timeLabel(event.created_at)}</span>
                            </div>
                            <p>{event.content}</p>
                            {event.result && <details><summary>查看处理结果</summary><div>{event.result}</div></details>}
                        </article>) : <div className="harness-empty">暂无事件。</div>}
                    </div>
                </section>
                <section className="harness-card">
                    <div className="harness-card-title"><div><h3>运行记录</h3><p>保留每批处理结果和模型消耗。</p></div></div>
                    <div className="harness-list">
                        {(snapshot?.runs ?? []).length ? snapshot!.runs.map(run => <article key={run.id} className="harness-item">
                            <div className="harness-item-meta">
                                <b>{run.status === 'processed' ? '已完成' : '失败'} · {run.event_count} 条</b>
                                <span className="harness-muted">{dateTimeLabel(run.created_at)} · {priorityLabel(run.priority)}</span>
                            </div>
                            <p>{run.result}</p>
                            <small>{run.model_calls} 次模型调用 · {run.input_chars} 字符输入</small>
                        </article>) : <div className="harness-empty">暂无处理记录。</div>}
                    </div>
                </section>
            </div>
            <section className="harness-card">
                <div className="harness-card-title"><div><h3>上下文决策</h3><p>系统根据动态规则、优先级、事件表达和已确认记忆决定如何处理。</p></div></div>
                <div className="harness-list">
                    {(snapshot?.decisions ?? []).length ? snapshot!.decisions.map(decision => <article key={decision.id} className="harness-item">
                        <div className="harness-item-meta">
                            <span className={`harness-priority p${decision.action === 'tell_now' ? 3 : decision.action === 'follow_up' ? 2 : 1}`}>{ACTIONS[decision.action] || decision.action}</span>
                            <b>{(snapshot?.events ?? []).find(event => event.id === decision.event_id)?.content?.slice(0, 80) || '事件'}</b>
                            <span className="harness-muted">{dateTimeLabel(decision.created_at)}</span>
                        </div>
                        <p>{decision.reason}</p>
                    </article>) : <div className="harness-empty">暂无决策记录。</div>}
                </div>
            </section>
        </>}

        {tab === 'rules' && <>
            <div className="harness-notice">
                <b>提醒指南 v{snapshot?.guideline.version ?? 0}</b> · {(snapshot?.guideline.specific.length ?? 0)} 条已学习规则，{(snapshot?.guideline.clues.length ?? 0)} 条待积累线索
                <button className="harness-quiet" onClick={() => void runLearning()}>立即整理反馈</button>
            </div>
            <div className="harness-columns">
                <section className="harness-card">
                    <div className="harness-card-title"><div><h3>用自然语言设置规则</h3><p>解析结果会先展示；你确认后才会启用。</p></div></div>
                    <label>规则描述<textarea value={ruleInstruction} onChange={event => setRuleInstruction(event.target.value)} maxLength={1000} rows={3} placeholder="例如：邮件里提到报销或发票时，立即提醒我" /></label>
                    <button className="harness-primary" onClick={() => void parseRule()}>解析规则</button>
                    {parsedRule && <div className="harness-rule-preview">
                        <label>动作<select value={parsedAction} onChange={event => setParsedAction(event.target.value)}>
                            {Object.entries(ACTIONS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                        </select></label>
                        <label>触发关键词<input value={parsedKeywords} onChange={event => setParsedKeywords(event.target.value)} placeholder="用顿号或逗号分隔" /></label>
                        <small>来源范围：{parsedRule.sources.join('、') || '所有来源'}。确认前可修改动作与关键词。</small>
                        <div className="harness-row"><button className="harness-primary" onClick={() => void saveRule()}>确认并启用</button></div>
                    </div>}
                </section>
                <section className="harness-card">
                    <div className="harness-card-title"><div><h3>已保存规则</h3><p>可随时停用或删除。</p></div></div>
                    <div className="harness-list">
                        {(snapshot?.guideline.specific ?? []).map((rule, index) => <article key={`learned-${index}`} className="harness-item">
                            <div className="harness-item-meta"><span className="harness-badge">学习规则</span><b>{rule}</b><span className="harness-muted">指南 v{snapshot?.guideline.version}</span></div>
                        </article>)}
                        {(snapshot?.guideline.clues ?? []).map((clue, index) => <article key={`clue-${index}`} className="harness-item">
                            <div className="harness-item-meta"><span className="harness-badge">学习线索</span><b>{clue.kind || clue.matter || '线索'}</b><span className="harness-muted">出现 {clue.seen ?? 0} 次</span></div>
                            <p>{clue.leaning}</p>
                        </article>)}
                        {(snapshot?.rules ?? []).length ? snapshot!.rules.map(rule => <article key={rule.id} className="harness-item">
                            <div className="harness-item-meta">
                                <b>{rule.instruction}</b>
                                <span className="harness-muted">{rule.enabled ? '已启用' : '已停用'}</span>
                            </div>
                            <p>动作：{ACTIONS[rule.action] || rule.action} · 关键词：{rule.keywords.join('、')}{rule.sources.length ? ` · 来源：${rule.sources.join('、')}` : ''}</p>
                            <div className="harness-row">
                                <button className="harness-quiet" onClick={() => void run(async () => { await api(`/rules/${rule.id}`, 'PATCH', { enabled: !rule.enabled }) })}>{rule.enabled ? '停用' : '启用'}</button>
                                <button className="harness-quiet" onClick={() => void run(async () => { if (window.confirm('删除这条动态规则？')) await api(`/rules/${rule.id}`, 'DELETE') })}>删除</button>
                            </div>
                        </article>) : null}
                        {!(snapshot?.rules.length || snapshot?.guideline.specific.length || snapshot?.guideline.clues.length) && <div className="harness-empty">还没有动态规则。添加规则或让系统从主动提醒反馈中学习。</div>}
                    </div>
                </section>
            </div>
        </>}

        {tab === 'watch' && <div className="harness-columns">
            <section className="harness-card">
                <div className="harness-card-title"><div><h3>文件变化监听</h3><p>只监听你明确添加的文件或目录；发现变化后会进入事件队列。</p></div></div>
                <label>文件或目录路径<input value={watchPath} onChange={event => setWatchPath(event.target.value)} maxLength={1000} placeholder="例如：D:\工作\项目\说明.docx" /></label>
                <label>显示名称<input value={watchLabel} onChange={event => setWatchLabel(event.target.value)} maxLength={180} placeholder="例如：项目说明文档" /></label>
                <label className="harness-checkbox"><input type="checkbox" checked={watchRecursive} onChange={event => setWatchRecursive(event.target.checked)} /> 目录递归统计文件变化</label>
                <div className="harness-form-footer"><span>保存时记录初始状态，之后由后台每秒轮询。</span><button className="harness-primary" onClick={() => void submitWatch()}>开始监听</button></div>
            </section>
            <section className="harness-card">
                <div className="harness-card-title"><div><h3>已监听路径</h3><p>变化会生成 source=file_watch 的 Harness 事件。</p></div></div>
                <div className="harness-list">
                    {(snapshot?.watchPaths ?? []).length ? snapshot!.watchPaths.map(item => <article key={item.id} className="harness-item">
                        <div className="harness-item-meta">
                            <span className="harness-badge">{item.recursive ? '目录递归' : '文件'}</span>
                            <b>{item.label || item.path}</b>
                            <span className="harness-muted">{item.enabled ? '监听中' : '已停用'}</span>
                        </div>
                        <p>{item.path}</p>
                        <small>最近快照：{item.snapshot_json || '已记录'} · 更新时间 {dateTimeLabel(item.updated_at)}</small>
                        <div className="harness-row">
                            <button className="harness-quiet" onClick={() => void run(async () => { if (window.confirm('删除这条文件监听？删除后不会再产生变化事件。')) await api(`/watch-paths/${item.id}`, 'DELETE') })}>删除监听</button>
                        </div>
                    </article>) : <div className="harness-empty">还没有监听路径。添加文件或目录后，后台会自动生成变化事件。</div>}
                </div>
            </section>
        </div>}
    </main>
}
