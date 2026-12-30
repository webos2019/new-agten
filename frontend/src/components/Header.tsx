import React from 'react'

export type View = 'chat' | 'trace' | 'kb' | 'kbqa' | 'voice' | 'rageval' | 'harness'

interface Props {
    mode: string
    onSetMode: (mode: string) => void
    hasMessages: boolean
    onRegenerate: () => void
    view: View
    onSetView: (view: View) => void
}

const VIEW_TABS: { id: View; label: string; hint: string }[] = [
    { id: 'chat', label: '对话', hint: '与 AI 助手对话' },
    { id: 'trace', label: '链路', hint: '推理链路可视化 · 查看 Agent 思考与执行轨迹' },
    { id: 'kb', label: '知识库', hint: '文档知识库 · 上传与管理' },
    { id: 'kbqa', label: '库问答', hint: '知识库问答 · 只答库内内容' },
    { id: 'voice', label: '语音', hint: '实时语音识别 + TTS 合成' },
    { id: 'rageval', label: 'RAG评估', hint: 'RAG 三元组评估 · 检索/忠实度/答案相关性' },
    { id: 'harness', label: 'Harness', hint: '事件合并、优先级调度与模型调用预算' },
]

type ThemePref = 'auto' | 'light' | 'dark'

/* 夜间时段: 18:00 ~ 次日 6:00 */
const NIGHT_START_HOUR = 18
const NIGHT_END_HOUR = 6

const isNightNow = (): boolean => {
    const h = new Date().getHours()
    return h >= NIGHT_START_HOUR || h < NIGHT_END_HOUR
}

const getStoredPref = (): ThemePref => {
    try {
        const v = localStorage.getItem('theme')
        return v === 'light' || v === 'dark' ? v : 'auto'
    } catch { return 'auto' }
}

const applyTheme = (pref: ThemePref): void => {
    const dark = pref === 'dark' || (pref === 'auto' && isNightNow())
    document.documentElement.classList.toggle('dark', dark)
}

const THEME_ORDER: ThemePref[] = ['auto', 'light', 'dark']

const Header: React.FC<Props> = ({ mode, onSetMode, hasMessages, onRegenerate, view, onSetView }) => {
    const [pref, setPref] = React.useState<ThemePref>(getStoredPref)

    /* 挂载与偏好变化时应用主题 */
    React.useEffect(() => {
        applyTheme(pref)
    }, [pref])

    /* 自动模式: 每分钟重算, 跨越 18/6 点边界时自动切换 */
    React.useEffect(() => {
        if (pref !== 'auto') return
        const timer = setInterval(() => applyTheme('auto'), 60_000)
        return () => clearInterval(timer)
    }, [pref])

    const cycleTheme = () => {
        const next = THEME_ORDER[(THEME_ORDER.indexOf(pref) + 1) % THEME_ORDER.length]
        setPref(next)
        try { localStorage.setItem('theme', next) } catch { /* ignore */ }
    }

    const themeTitle = pref === 'auto'
        ? `自动跟随时间（${NIGHT_START_HOUR}:00-${NIGHT_END_HOUR}:00 夜间），点击切换`
        : pref === 'light'
        ? '日间模式（固定），点击切换'
        : '夜间模式（固定），点击切换'

    /* ── 模型切换 ── */
    const [modelCfg, setModelCfg] = React.useState<{ active: string; model: string } | null>(null)
    const [modelOpen, setModelOpen] = React.useState(false)
    const [switching, setSwitching] = React.useState(false)

    React.useEffect(() => {
        fetch('/api/model')
            .then(r => r.json())
            .then(d => setModelCfg({ active: d.active, model: d.model }))
            .catch(() => { /* 查询失败不阻塞界面 */ })
    }, [])

    const switchModel = async (provider: string) => {
        setModelOpen(false)
        setSwitching(true)
        try {
            const res = await fetch('/api/model', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ provider }),
            })
            const data = await res.json()
            if (data.ok) {
                setModelCfg({ active: provider, model: data.model })
            } else {
                alert(data.error || '切换失败')
            }
        } catch {
            alert('切换失败：无法连接服务')
        } finally {
            setSwitching(false)
        }
    }

    const modelLabel = switching
        ? '切换中…'
        : modelCfg
            ? (modelCfg.active === 'local' ? '本地模型' : modelCfg.active === 'cloud' ? '云端模型' : modelCfg.model)
            : '模型'

    const subtitle = view === 'trace'
        ? '推理链路 · Agent 思考与执行轨迹可视化'
        : view === 'kb'
        ? '知识库 · 文档上传与管理'
        : view === 'kbqa'
        ? '知识库问答 · 只依据库内内容作答，无依据则明确告知不存在'
        : view === 'voice'
        ? '语音聊天 · 实时识别 + TTS 合成'
        : view === 'rageval'
        ? 'RAG 评估 · LLM-as-judge 三维评分（上下文相关性 / 忠实度 / 答案相关性）'
        : view === 'harness'
        ? 'Agent Harness · 事件接入、合并调度与成本控制'
        : mode === 'auto' ? '自动模式 · 按消息内容选择工具' : mode === 'utility-skill' ? '实用工具模式' : '文件与天气模式'
    return (
        <header className="header flex shrink-0 items-center justify-between px-3 py-2 relative z-10 sm:px-4 sm:py-3">
            <div className="flex shrink-0 items-center gap-2 sm:gap-3">
                <div className="header-icon">&lt;/&gt;</div>
                <div className="min-w-0">
                    <h1 className="header-title">AI 助手</h1>
                    <p className="header-subtitle hidden truncate sm:block">{subtitle}</p>
                </div>
            </div>
            <div className="header-toolbar relative z-10 flex shrink-0 items-center gap-1.5 sm:gap-2">
                {/* 模型切换 */}
                <div className="model-switch relative">
                    <button
                        className="action-btn flex items-center gap-1 rounded-md px-2.5 py-1.5 text-xs"
                        onClick={() => setModelOpen(o => !o)}
                        disabled={switching}
                        title="点击切换模型后端（本地 / 云端），切换后立即生效"
                    >
                        <svg className="h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 3v2M15 3v2M9 19v2M15 19v2M3 9h2M3 15h2M19 9h2M19 15h2M7 7h10v10H7zM7 12h10" /></svg>
                        <span className="hidden sm:inline max-w-[7rem] truncate">{modelLabel}</span>
                        <svg className={`h-3 w-3 transition-transform ${modelOpen ? 'rotate-180' : ''}`} fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" /></svg>
                    </button>
                    {modelOpen && (
                        <div className="model-switch-menu">
                            <button
                                className={`model-switch-item ${modelCfg?.active === 'local' ? 'active' : ''}`}
                                onClick={() => switchModel('local')}
                            >
                                <span>🖥️ 本地 MiniCPM5-2B</span>
                            </button>
                            <button
                                className={`model-switch-item ${modelCfg?.active === 'cloud' ? 'active' : ''}`}
                                onClick={() => switchModel('cloud')}
                            >
                                <span>☁️ 云端 sensenova-6.8</span>
                            </button>
                        </div>
                    )}
                </div>
                {/* 视图切换 */}
                <div className="mode-selector flex shrink-0 overflow-hidden rounded-md">
                    {VIEW_TABS.map(tab => (
                        <button
                            key={tab.id}
                            className={`mode-btn px-2.5 py-1.5 text-xs sm:px-3 ${view === tab.id ? 'active' : ''}`}
                            onClick={() => onSetView(tab.id)}
                            title={tab.hint}
                        >{tab.label}</button>
                    ))}
                </div>
                {view === 'chat' && (
                    <div className="mode-selector flex shrink-0 overflow-hidden rounded-md">
                        <button
                            className={`mode-btn px-2.5 py-1.5 text-xs sm:px-3 ${mode === 'auto' ? 'active' : ''}`}
                            onClick={() => onSetMode('auto')}
                            title="按消息内容自动选择工具：链接/文件走文件模式，计算/天气等走工具模式"
                        >自动</button>
                        <button
                            className={`mode-btn px-2.5 py-1.5 text-xs sm:px-3 ${mode === 'utility-skill' ? 'active' : ''}`}
                            onClick={() => onSetMode('utility-skill')}
                            title="固定使用实用工具模式（计算、时间、换算、天气、定位）"
                        >工具</button>
                        <button
                            className={`mode-btn px-3 py-1.5 text-xs ${mode === 'reader-skill' ? 'active' : ''}`}
                            onClick={() => onSetMode('reader-skill')}
                            title="固定使用文件与网页读取模式"
                        >文件</button>
                    </div>
                )}
                {view === 'chat' && hasMessages && (
                    <button className="action-btn flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs" onClick={onRegenerate} title="重新生成上一个回答">
                        <svg className="icon h-3.5 w-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" /></svg>
                        重新生成
                    </button>
                )}
                <button
                    className="action-btn theme-btn flex items-center gap-1 rounded-md px-2.5 py-1.5 text-xs"
                    onClick={cycleTheme}
                    title={themeTitle}
                >
                    {pref === 'auto' && (
                        <svg className="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z" /></svg>
                    )}
                    {pref === 'light' && (
                        <svg className="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 3v1m0 16v1m9-9h-1M4 12H3m15.364 6.364l-.707-.707M6.343 6.343l-.707-.707m12.728 0l-.707.707M6.343 17.657l-.707.707M16 12a4 4 0 11-8 0 4 4 0 018 0z" /></svg>
                    )}
                    {pref === 'dark' && (
                        <svg className="h-4 w-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M20.354 15.354A9 9 0 018.646 3.646 9.003 9.003 0 0012 21a9.003 9.003 0 008.354-5.646z" /></svg>
                    )}
                    <span className="hidden sm:inline">{pref === 'auto' ? '自动' : pref === 'light' ? '日间' : '夜间'}</span>
                </button>
            </div>
        </header>
    )
}

export default Header
