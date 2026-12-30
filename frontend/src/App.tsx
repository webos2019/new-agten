import { useState, useEffect, useCallback, useRef } from 'react'
import Header, { type View } from './components/Header'
import ChatBody from './components/ChatBody'
import Footer from './components/Footer'
import ConversationSidebar from './components/ConversationSidebar'
import QuestionOutline from './components/QuestionOutline'
import ArtifactPanel from './components/ArtifactPanel'
import ErrorBoundary from './components/ErrorBoundary'
import KnowledgeBase from './components/KnowledgeBase'
import KbQA from './components/KbQA'
import VoiceChat from './components/VoiceChat'
import RagEval from './components/RagEval'
import ReasoningTrace from './components/ReasoningTrace'
import Harness from './components/Harness'
import { useChat } from './hooks/useChat'
import { useConversations } from './hooks/useConversations'
import { useInputHistory } from './hooks/useInputHistory'
import { slashCommands, atReferences } from './types'
import type { UploadedFile, StructuredRequest, AtReference } from './types'

export default function App() {
    const [view, setView] = useState<View>('chat')
    const [mode, setMode] = useState('auto')
    const [clientIP, setClientIP] = useState<string | null>(null)
    const [uploadedFiles, setUploadedFiles] = useState<UploadedFile[]>([])
    const [atRefs, setAtRefs] = useState<AtReference[]>(atReferences)
    const [sidebarCollapsed, setSidebarCollapsed] = useState(false)
    const [panelCollapsed, setPanelCollapsed] = useState(false)
    // 提问大纲
    const [outlineCollapsed, setOutlineCollapsed] = useState(false)
    const [outlineActive, setOutlineActive] = useState(-1)
    const [jumpTarget, setJumpTarget] = useState<{ msgIndex: number; nonce: number } | null>(null)
    const jumpNonce = useRef(0)
    const autoHydratedRef = useRef(false)

    const handleJumpToQuestion = useCallback((msgIndex: number) => {
        jumpNonce.current += 1
        setJumpTarget({ msgIndex, nonce: jumpNonce.current })
    }, [])

    const chat = useChat()
    const conversations = useConversations()
    const inputHistory = useInputHistory()

    // Fetch public IP on mount
    useEffect(() => {
        fetch('https://api.ipify.org?format=json')
            .then(r => r.json())
            .then(data => {
                if (data.ip) {
                    setClientIP(data.ip)
                    setAtRefs(prev => [...prev, {
                        label: 'IP: ' + data.ip, type: 'context',
                        desc: '客户端公网IP地址', keywords: ['ip', 'IP', '地址'],
                    }])
                }
            })
            .catch(() => {})
    }, [])

    // ─── 刷新页面后自动恢复上次选中的会话 ─────────────
    useEffect(() => {
        if (autoHydratedRef.current) return
        if (!conversations.selectedId || conversations.isDraft) return
        if (chat.messages.length > 0 || chat.isStreaming) return
        autoHydratedRef.current = true
        let cancelled = false
        ;(async () => {
            const data = await conversations.selectConversation(conversations.selectedId)
            if (!cancelled && data) chat.hydrate(data)
        })()
        return () => { cancelled = true }
    }, [conversations.selectedId, conversations.isDraft, chat.messages.length, chat.isStreaming])

    // Expose setMode and clearMessages for slash commands
    useEffect(() => {
        ;(window as any).__setMode = setMode
        ;(window as any).__clearMessages = chat.clearToDraft
    }, [chat.clearToDraft])


    // ─── 新建空白草稿 ─────────────────────────────────
    const handleNewChat = useCallback(() => {
        if (chat.isStreaming) return
        chat.clearToDraft()
        conversations.startNewDraft()
    }, [chat, conversations])

    // ─── 切换会话 (服务端校验 + hydration) ─────────────
    const handleSelectConversation = useCallback(async (conversationId: string) => {
        if (chat.isStreaming) return
        const data = await conversations.selectConversation(conversationId)
        if (data) {
            chat.hydrate(data)
        }
    }, [chat, conversations])

    // ─── 删除会话 ─────────────────────────────────────
    const handleDeleteConversation = useCallback(async (conversationId: string) => {
        if (chat.isStreaming) return
        const newSelectedId = await conversations.deleteConversation(conversationId)
        if (conversationId === conversations.selectedId) {
            if (newSelectedId) {
                const data = await conversations.selectConversation(newSelectedId)
                if (data) chat.hydrate(data)
            } else {
                chat.clearToDraft()
                conversations.startNewDraft()
            }
        }
    }, [chat, conversations])

    // ─── 发送消息 ──────────────────────────────────────
    const handleSend = useCallback(async (rawText: string, structured: StructuredRequest) => {
        inputHistory.addToHistory(rawText)

        const sessionContext: { sessionId: string; conversationId?: string; createConversation?: boolean } = {
            sessionId: conversations.sessionId,
        }
        if (conversations.isDraft) {
            const title = rawText.slice(0, 30) || '新对话'
            const result = await conversations.createConversation(title)
            if (result) {
                sessionContext.conversationId = result.conversationId
            } else {
                sessionContext.createConversation = true
            }
        } else if (conversations.selectedId) {
            sessionContext.conversationId = conversations.selectedId
            conversations.touchConversation(conversations.selectedId)
        }

        chat.sendMessage(rawText, structured, mode, clientIP, uploadedFiles, sessionContext)
        setUploadedFiles([])
    }, [chat, mode, clientIP, uploadedFiles, inputHistory, conversations])

    const handleFileDrop = useCallback((files: FileList) => {
        for (let i = 0; i < files.length; i++) {
            const file = files[i]
            const ext = '.' + file.name.split('.').pop()?.toLowerCase()
            const allowed = ['.py','.js','.ts','.jsx','.tsx','.go','.rs','.java','.md','.json','.yaml','.yml','.css','.scss','.sql','.sh','.bash','.toml','.xml','.html','.vue','.svelte','.c','.cpp','.h','.hpp','.rb','.php','.swift','.kt','.dart','.txt']
            if (!allowed.includes(ext) || file.size > 1024 * 1024) continue
            const reader = new FileReader()
            reader.onload = (e) => {
                const content = e.target?.result as string
                setUploadedFiles(prev => [...prev, { name: file.name, size: file.size, type: ext.slice(1), content }])
                setAtRefs(prev => [...prev, { label: file.name, type: 'file', desc: '已上传的文件', data: { file: file.name, content } }])
            }
            reader.readAsText(file)
        }
    }, [])

    const handleFileSelect = useCallback((files: FileList) => {
        handleFileDrop(files)
    }, [handleFileDrop])

    const handleFileRemove = useCallback((index: number) => {
        setUploadedFiles(prev => prev.filter((_, i) => i !== index))
    }, [])

    const recordGaFeedback = useCallback(async (kind: 'thumbs_up' | 'thumbs_down' | 'regenerate' | 'interrupted', questionIndex?: number, answerOverride?: string) => {
        const index = questionIndex ?? chat.messages.length - 1
        let question = ''
        let answer = answerOverride || ''
        if (questionIndex !== undefined) {
            const target = chat.messages[questionIndex]
            if (!target || target.role !== 'assistant') return
            answer ||= target.content
            for (let i = questionIndex - 1; i >= 0; i--) {
                if (chat.messages[i].role === 'user') { question = chat.messages[i].content; break }
            }
        } else {
            for (let i = index; i >= 0; i--) {
                const item = chat.messages[i]
                if (!answer && item.role === 'assistant') answer = item.content
                else if (item.role === 'user') { question = item.content; break }
            }
        }
        if (!question.trim()) return
        try {
            await fetch('/api/ga-feedback', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ question, answer, kind }) })
        } catch { /* feedback is best-effort and never blocks chat */ }
    }, [chat.messages])

    const handleCancelChat = useCallback(() => {
        const partial = chat.streamingText
        if (partial.trim()) void recordGaFeedback('interrupted', undefined, partial)
        chat.cancelStream()
    }, [chat.streamingText, chat.cancelStream, recordGaFeedback])

    const handleChatFeedback = useCallback((kind: 'thumbs_up' | 'thumbs_down', messageIndex: number) => {
        void recordGaFeedback(kind, messageIndex)
    }, [recordGaFeedback])

    const handleRouteFeedback = useCallback(async (messageIndex: number) => {
        const assistant = chat.messages[messageIndex]
        const question = chat.messages.slice(0, messageIndex).reverse().find(message => message.role === 'user')
        if (!assistant || assistant.role !== 'assistant' || !question) return
        const text = window.prompt('这条回答的路由哪里错了？请给出正确意图，例如：需要天气工具 / 这是普通聊天 / 应该拒绝。')
        if (!text?.trim()) return
        const labels: Array<[RegExp, string, string]> = [
            [/天气|气温|预报|天气工具/, 'needs_tool', 'tool'],
            [/时间|几点|日期工具/, 'needs_tool', 'tool'],
            [/计算|换算|计算工具/, 'needs_tool', 'tool'],
            [/普通聊天|不需要工具|直接回答/, 'needs_tool', 'no_tool'],
            [/拒绝|越界|不该回答/, 'response_mode', 'unsafe'],
            [/澄清|反问|需求模糊/, 'response_mode', 'vague'],
            [/社交|问候|直接回答/, 'response_mode', 'social'],
        ]
        const match = labels.find(([pattern]) => pattern.test(text))
        if (!match) { window.alert('暂未识别正确路由标签，请包含“天气工具、普通聊天、拒绝、澄清或问候”等词。'); return }
        try {
            await fetch('/api/rdm-feedback', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text: `用户问题：${question.content}\n助手回答：${assistant.content}`, node: match[1], correct_label: match[2] }) })
            setMessage('路由纠偏已记录，后台将重新训练 RDM 语义模型。')
        } catch { setMessage('路由纠偏提交失败。') }
    }, [chat.messages])

    const handleRegenerate = useCallback(() => {
        void recordGaFeedback('regenerate')
        const result = chat.regenerate()
        if (result) {
            setUploadedFiles(result.files)
            const sessionContext = conversations.selectedId
                ? { sessionId: conversations.sessionId, conversationId: conversations.selectedId }
                : { sessionId: conversations.sessionId }
            chat.sendMessage(result.text, null, mode, clientIP, result.files, sessionContext)
        }
    }, [chat, mode, clientIP, conversations, recordGaFeedback])

    const handleRetry = useCallback(() => {
        const result = chat.retry()
        if (result) {
            setUploadedFiles(result.files)
            const sessionContext = conversations.selectedId
                ? { sessionId: conversations.sessionId, conversationId: conversations.selectedId }
                : { sessionId: conversations.sessionId }
            chat.sendMessage(result.text, null, mode, clientIP, result.files, sessionContext)
        }
    }, [chat, mode, clientIP, conversations])

    const isRetrying = chat.status === 'retrying'

    return (
        <div className="flex h-screen overflow-hidden">
            {/* 左侧会话边栏 — DeepSeek 风格 */}
            <ConversationSidebar
                conversations={conversations.conversations}
                selectedId={conversations.selectedId}
                isDraft={conversations.isDraft}
                disabled={chat.isStreaming}
                collapsed={sidebarCollapsed}
                onToggleCollapse={() => setSidebarCollapsed(!sidebarCollapsed)}
                onNewChat={handleNewChat}
                onSelect={handleSelectConversation}
                onDelete={handleDeleteConversation}
                onRename={conversations.renameConversation}
            />

            {/* 左侧第二栏 — 提问大纲 */}
            {view === 'chat' && (
                <QuestionOutline
                    messages={chat.messages}
                    activeIndex={outlineActive}
                    collapsed={outlineCollapsed}
                    onToggleCollapse={() => setOutlineCollapsed(!outlineCollapsed)}
                    onJump={handleJumpToQuestion}
                />
            )}

            {/* 右侧主区域 — 宽度为左侧会话栏的 2 倍 */}
            <div className="flex min-w-0 flex-1 flex-col overflow-hidden">
                <Header
                    mode={mode}
                    onSetMode={setMode}
                    hasMessages={chat.messages.length > 0}
                    onRegenerate={handleRegenerate}
                    view={view}
                    onSetView={setView}
                />
                {view === 'trace' ? (
                    <div className="flex-1 overflow-auto trace-view-container">
                        <ErrorBoundary>
                            <ReasoningTrace
                                messages={chat.messages}
                                isStreaming={chat.isStreaming}
                                streamingBlocks={chat.streamingBlocks}
                                streamingText={chat.streamingText}
                                onDemo={chat.demoStream}
                            />
                        </ErrorBoundary>
                    </div>
                ) : view === 'kb' ? (
                    <div className="flex-1 overflow-auto kb-view-container">
                        <ErrorBoundary><KnowledgeBase sessionId={conversations.sessionId} /></ErrorBoundary>
                    </div>
                ) : view === 'kbqa' ? (
                    <div className="flex-1 overflow-hidden kbqa-view-container">
                        <ErrorBoundary><KbQA sessionId={conversations.sessionId} /></ErrorBoundary>
                    </div>
                ) : view === 'voice' ? (
                    <div className="flex-1 overflow-hidden voicechat-view-container">
                        <ErrorBoundary><VoiceChat sessionId={conversations.sessionId} /></ErrorBoundary>
                    </div>
                ) : view === 'rageval' ? (
                    <div className="flex-1 overflow-hidden rageval-view-container">
                        <ErrorBoundary><RagEval sessionId={conversations.sessionId} /></ErrorBoundary>
                    </div>
                ) : view === 'harness' ? (
                    <div className="flex-1 overflow-auto harness-view-container">
                        <ErrorBoundary><Harness /></ErrorBoundary>
                    </div>
                ) : (
                    <>
                        <ChatBody
                            messages={chat.messages}
                            isStreaming={chat.isStreaming}
                            streamingText={chat.streamingText}
                            streamingBlocks={chat.streamingBlocks}
                            error={chat.error}
                            mode={mode}
                            onSendText={(t) => handleSend(t, null)}
                            onFeedback={handleChatFeedback}
                            onRouteFeedback={handleRouteFeedback}
                            onActiveQuestionChange={setOutlineActive}
                            jumpTo={jumpTarget}
                        />
                        <Footer
                            isStreaming={chat.isStreaming}
                            isRetrying={isRetrying}
                            slashCommands={slashCommands}
                            atReferences={atRefs}
                            onSend={handleSend}
                            onFileDrop={handleFileDrop}
                            onFileSelect={handleFileSelect}
                            onFileRemove={handleFileRemove}
                            uploadedFiles={uploadedFiles}
                            onCancel={handleCancelChat}
                            onDemo={chat.demoStream}
                            onVizDemo={chat.demoVizStream}
                            tokenUsage={chat.tokenUsage}
                        />
                    </>
                )}
            </div>

            {/* 右侧第三栏 — 产物与附件 */}
            {view === 'chat' && (
                <ArtifactPanel
                    messages={chat.messages}
                    isStreaming={chat.isStreaming}
                    collapsed={panelCollapsed}
                    onToggleCollapse={() => setPanelCollapsed(!panelCollapsed)}
                />
            )}
        </div>
    )
}
