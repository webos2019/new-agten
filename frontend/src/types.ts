// ─── Types ─────────────────────────────────────────────

export type ChatStatus = 'idle' | 'loading' | 'streaming' | 'retrying' | 'error'

// ─── Token Usage ───────────────────────────────────────
export interface TokenUsage {
    promptTokens: number
    completionTokens: number
    totalTokens: number
    cachedTokens?: number
    calls?: number
    contextWindow: number
    source: 'api' | 'estimate'
}

export interface UploadedFile {
    name: string
    size: number
    type: string
    content: string
}

export interface ChatBlock {
    type: string
    content?: string
    toolCallId?: string
    toolName?: string
    toolArgs?: Record<string, unknown>
    toolResult?: string
    isValid?: boolean
    resourceName?: string
    resourceUri?: string
    serverId?: string
    isTruncated?: boolean
    previewChars?: number
    // Drawcast 白板视频
    videoUrl?: string
    // Agent step fields
    actionType?: string
    title?: string
    stepIndex?: number
    status?: string
    summary?: string
    durationMs?: number
    runId?: string
}

export interface ChatMessage {
    role: 'user' | 'assistant' | 'system'
    content: string
    files?: UploadedFile[]
    blocks?: ChatBlock[]
    structured?: StructuredRequest | null
}

export interface StructuredRequest {
    rawText: string
    segments: Array<{ type: string; content?: string; chipType?: string; label?: string; data?: unknown }>
    chips: Array<{ type: string; label: string; data?: unknown }>
}

export interface SlashCommand {
    label: string
    icon: string
    desc: string
    alias?: string[]
    action: (editor: AIInputEditorHandle) => void
}

export interface AtReference {
    label: string
    type: string
    desc: string
    keywords?: string[]
    data?: unknown
}

// Editor handle interface (for slash command callbacks)
export interface AIInputEditorHandle {
    clear(): void
    insertToolReference(toolName: string): void
    insertSkillReference(skillName: string): void
    insertDocReference(docUri: string): void
    setValue(text: string): void
}

// ─── Slash Commands & At References ─────────────────────

export const slashCommands: SlashCommand[] = [
    { label: '切换工具模式', icon: '🔧', desc: '切换到实用工具技能', alias: ['tool', '工具'],
      action: (ed) => { /* handled in App */ (window as any).__setMode?.('utility-skill'); ed.clear(); } },
    { label: '切换文件模式', icon: '📁', desc: '切换到文件与天气技能', alias: ['file', '文件', 'reader'],
      action: (ed) => { (window as any).__setMode?.('reader-skill'); ed.clear(); } },
    { label: '生成画板视频', icon: '🎬', desc: '用 drawcast 生成带旁白的白板讲解视频', alias: ['video', '视频', '画板', '动画'],
      action: (ed) => { (window as any).__setMode?.('video-skill'); ed.insertSkillReference('video-skill'); ed.setValue('请生成一个白板讲解视频：'); } },
    { label: '生成任务清单', icon: '📋', desc: '基于版本方案生成 Tasklist 草稿', alias: ['tasklist', 'task', '任务'],
      action: (ed) => { ed.insertSkillReference('tasklist'); } },
    { label: '引用计算器', icon: '🔢', desc: '插入计算器工具引用', alias: ['calc', '计算'],
      action: (ed) => { ed.insertToolReference('calculator'); } },
    { label: '引用天气查询', icon: '🌤', desc: '插入天气工具引用', alias: ['weather', '天气'],
      action: (ed) => { ed.insertToolReference('get_weather'); } },
    { label: '引用文件读取', icon: '📄', desc: '插入文件读取引用', alias: ['read', '文件读取'],
      action: (ed) => { ed.insertToolReference('local-text-read'); } },
    { label: '引用版本方案 v0.1.0', icon: '📑', desc: 'docs://versions/v0.1.0-controlled-version-plan-to-tasklist-agent.md', alias: ['version', '版本', 'v0.1'],
      action: (ed) => { ed.insertDocReference('docs://versions/v0.1.0-controlled-version-plan-to-tasklist-agent.md'); } },
    { label: '引用版本方案 v0.2.0', icon: '📑', desc: 'docs://versions/v0.2.0-agent-trace-panel.md', alias: ['version', '版本', 'v0.2'],
      action: (ed) => { ed.insertDocReference('docs://versions/v0.2.0-agent-trace-panel.md'); } },
    { label: '清空对话', icon: '🗑', desc: '清空当前对话历史', alias: ['clear', '清空'],
      action: (ed) => { (window as any).__clearMessages?.(); ed.clear(); } },
]

export const atReferences: AtReference[] = [
    { label: 'calculator', type: 'tool', desc: '数学计算器', keywords: ['calc', '计算', 'math', '计算器'] },
    { label: 'datetime', type: 'tool', desc: '日期时间查询', keywords: ['time', '时间', 'date', '日期'] },
    { label: 'get_weather', type: 'tool', desc: '天气查询', keywords: ['weather', '天气', '温度'] },
    { label: 'get_location', type: 'tool', desc: '地理位置', keywords: ['location', '位置', 'ip', '地理'] },
    { label: 'unit_convert', type: 'tool', desc: '单位换算', keywords: ['unit', '换算', '转换'] },
    { label: 'text_transform', type: 'tool', desc: '文本转换', keywords: ['text', '文本', 'markdown', 'json'] },
    { label: 'web_browse', type: 'tool', desc: '网页浏览', keywords: ['web', '网页', 'url', 'browse'] },
    { label: 'local-text-read', type: 'tool', desc: '本地文件读取', keywords: ['file', '文件', 'read'] },
    { label: 'list_files', type: 'tool', desc: '目录列表', keywords: ['list', '目录', 'files'] },
    { label: 'docs://versions/v0.1.0-controlled-tasklist-agent.md', type: 'doc', desc: '版本方案 v0.1.0', keywords: ['version', '版本', 'v0.1', 'tasklist', 'agent'] },
    { label: 'docs://versions/v0.1.0-controlled-version-plan-to-tasklist-agent.md', type: 'doc', desc: '版本方案 v0.1.0 (完整名)', keywords: ['version', '版本', 'v0.1', 'tasklist', 'agent', 'plan'] },
    { label: 'docs://versions/v0.2.0-agent-trace-panel.md', type: 'doc', desc: '版本方案 v0.2.0', keywords: ['version', '版本', 'v0.2', 'trace', 'panel'] },
    { label: '当前IP', type: 'context', desc: '引用客户端IP地址' },
    { label: '对话历史', type: 'context', desc: '引用最近的对话历史' },
    { label: 'utility-skill', type: 'skill', desc: '工具技能模式' },
    { label: 'reader-skill', type: 'skill', desc: '文件与天气技能模式' },
]
