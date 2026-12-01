import { useState, useRef, useCallback, useEffect } from 'react'
import type { ChatMessage, ChatBlock, ChatStatus, StructuredRequest, UploadedFile, TokenUsage } from '../types'
import { useStreamTextBuffer } from './useStreamTextBuffer'
import { estimateConversation, estimateTokens, DEFAULT_CONTEXT_WINDOW } from '../lib/tokenEstimate'

const MAX_CONTEXT_ROUNDS = 8

export function useChat() {
    const [messages, setMessages] = useState<ChatMessage[]>([])
    const [status, setStatus] = useState<ChatStatus>('idle')
    const [error, setError] = useState<string | null>(null)
    const [streamingBlocks, setStreamingBlocks] = useState<ChatBlock[]>([])
    const [streamingText, setStreamingText] = useState('')
    // token 用量：优先真实 API usage，演示/错误时用估算兜底
    const [tokenUsage, setTokenUsage] = useState<TokenUsage | null>(null)
    const abortRef = useRef<AbortController | null>(null)

    const isStreaming = status === 'loading' || status === 'streaming'

    // 从 usage chunk 构造状态（真实数据）
    const applyUsageChunk = useCallback((chunk: any) => {
        setTokenUsage({
            promptTokens: chunk.promptTokens || 0,
            completionTokens: chunk.completionTokens || 0,
            totalTokens: chunk.totalTokens || 0,
            cachedTokens: chunk.cachedTokens || 0,
            calls: chunk.calls || 1,
            contextWindow: chunk.contextWindow || DEFAULT_CONTEXT_WINDOW,
            source: 'api',
        })
    }, [])

    // 估算兜底：根据当前消息 + 本轮回复文本
    const applyEstimate = useCallback((msgs: ChatMessage[], reply: string) => {
        const prompt = estimateConversation(msgs)
        const completion = estimateTokens(reply)
        setTokenUsage({
            promptTokens: prompt,
            completionTokens: completion,
            totalTokens: prompt + completion,
            calls: 1,
            contextWindow: DEFAULT_CONTEXT_WINDOW,
            source: 'estimate',
        })
    }, [])

    // ─── 文本增量缓冲: 合并高频 text/reasoning delta ─────
    const handleFlush = useCallback((partType: 'text' | 'reasoning', accumulated: string) => {
        if (partType === 'text') {
            setStreamingText(prev => prev + accumulated)
            setStreamingBlocks(prev => {
                const next = [...prev]
                const last = next[next.length - 1]
                if (last && last.type === 'text') last.content = (last.content || '') + accumulated
                else next.push({ type: 'text', content: accumulated })
                return next
            })
        } else {
            setStreamingBlocks(prev => {
                const next = [...prev]
                const last = next[next.length - 1]
                if (last && last.type === 'reasoning') last.content = (last.content || '') + accumulated
                else next.push({ type: 'reasoning', content: accumulated })
                return next
            })
        }
    }, [])

    const { enqueue, flush, flushAndClear, reset } = useStreamTextBuffer(handleFlush)

    // ─── addChunk: text/reasoning 走缓冲，结构性 chunk 先 flush ──
    const addChunk = useCallback((chunk: any) => {
        if (chunk.type === 'text') { enqueue('text', chunk.content || ''); return }
        if (chunk.type === 'reasoning') { enqueue('reasoning', chunk.content || ''); return }

        flush()

        setStreamingBlocks(prev => {
            const next = [...prev]
            switch (chunk.type) {
                case 'tool_call':
                    next.push({ type: 'tool_call', toolName: chunk.toolName || '', toolArgs: chunk.toolArgs || {}, serverId: chunk.serverId, content: '' })
                    break
                case 'tool_result':
                    next.push({ type: 'tool_result', toolName: chunk.toolName || '', toolResult: chunk.toolResult || '', isValid: chunk.isValid, serverId: chunk.serverId, content: chunk.toolResult || '' })
                    break
                case 'resource_start':
                    next.push({ type: 'resource_start', resourceName: chunk.resourceName || '', resourceUri: chunk.resourceUri || '', serverId: chunk.serverId, content: '' })
                    break
                case 'resource_end':
                    next.push({ type: 'resource_end', content: chunk.contentPreview || '', resourceName: chunk.resourceName, resourceUri: chunk.resourceUri, serverId: chunk.serverId, isTruncated: chunk.isTruncated, previewChars: chunk.previewChars })
                    break
                case 'resource_error':
                    next.push({ type: 'resource_error', content: chunk.error || '', resourceName: chunk.resourceName, resourceUri: chunk.resourceUri, serverId: chunk.serverId })
                    break
                case 'error':
                    next.push({ type: 'text', content: '⚠️ 错误：' + (chunk.error || '服务端错误') })
                    break
                case 'recovering':
                    next.push({ type: 'text', content: '🔄 ' + chunk.message })
                    break
                case 'recovery_fallback':
                    next.push({ type: 'text', content: '📌 ' + chunk.message + ' (' + chunk.fallbackMethod + ')' })
                    break
                case 'agent_step_start': {
                    const lastStep = next[next.length - 1]
                    if (lastStep && lastStep.type === 'agent_step' && lastStep.runId === chunk.runId && lastStep.status === 'pending') {
                        lastStep.actionType = chunk.actionType
                        lastStep.title = chunk.title
                        lastStep.stepIndex = chunk.stepIndex
                    } else {
                        next.push({ type: 'agent_step', runId: chunk.runId, stepIndex: chunk.stepIndex, actionType: chunk.actionType, title: chunk.title, status: 'pending', content: '' })
                    }
                    break
                }
                case 'agent_step_end': {
                    const matchingStep = [...next].reverse().find(b => b.type === 'agent_step' && b.runId === chunk.runId && b.stepIndex === chunk.stepIndex)
                    if (matchingStep) {
                        matchingStep.status = chunk.status
                        matchingStep.summary = chunk.summary
                        matchingStep.durationMs = chunk.durationMs
                    } else {
                        next.push({ type: 'agent_step', runId: chunk.runId, stepIndex: chunk.stepIndex, status: chunk.status, summary: chunk.summary, durationMs: chunk.durationMs, content: '' })
                    }
                    break
                }
            }
            return next
        })

        if (chunk.type === 'error') setStatus('retrying')
    }, [enqueue, flush])

    const trimMsgs = useCallback((msgs: ChatMessage[]): ChatMessage[] => {
        const indices = msgs.map((m, i) => m.role === 'assistant' ? i : -1).filter(i => i !== -1)
        if (indices.length <= MAX_CONTEXT_ROUNDS) return msgs
        return msgs.slice(indices[indices.length - MAX_CONTEXT_ROUNDS])
    }, [])

    // ─── 恢复会话 (从 hydration 数据加载消息) ──────────
    const hydrate = useCallback((data: {
        messages?: Array<{ id: string; role: string; text: string }>
        summary?: string
        pinnedDecisions?: string[]
    }) => {
        const hydrated = (data.messages || []).map(m => ({
            role: m.role as 'user' | 'assistant',
            content: m.text,
        }))
        setMessages(hydrated)
        // 切换会话时按历史消息估算 usage（历史没有 api usage 记录）
        if (hydrated.length > 0) {
            applyEstimate(hydrated, '')
        } else {
            setTokenUsage(null)
        }
        setError(null)
        setStreamingBlocks([])
        setStreamingText('')
        reset()
        setStatus('idle')
    }, [reset, applyEstimate])

    // ─── 清空到空白草稿 ────────────────────────────────
    const clearToDraft = useCallback(() => {
        setMessages([])
        setStreamingBlocks([])
        setStreamingText('')
        setTokenUsage(null)
        setError(null)
        reset()
        setStatus('idle')
        if (abortRef.current) { abortRef.current.abort(); abortRef.current = null }
    }, [reset])

    // ─── 发送消息 ────────────────────────────────────────────────────────────────────────────
    const sendMessage = useCallback(async (
        rawText: string,
        structured: StructuredRequest | null,
        mode: string,
        clientIP: string | null,
        uploadedFiles: UploadedFile[],
        sessionContext?: { sessionId: string; conversationId?: string; createConversation?: boolean },
    ) => {
        if (!rawText.trim() && uploadedFiles.length === 0) return
        if (status === 'loading' || status === 'streaming') return
        if (abortRef.current) abortRef.current.abort()
        abortRef.current = new AbortController()

        setError(null)
        setStatus('loading')
        setStreamingBlocks([])
        setStreamingText('')
        reset()

        const userMessage: ChatMessage = {
            role: 'user',
            content: rawText,
            files: uploadedFiles.length > 0 ? [...uploadedFiles] : undefined,
        }
        const updatedMessages = [...messages, userMessage]
        setMessages(updatedMessages)

        const requestPayload: Record<string, unknown> = {
            messages: [...messages, {
                role: 'user',
                content: rawText,
                files: uploadedFiles.length > 0 ? [...uploadedFiles] : undefined,
                structured: structured || null,
            }],
            skill: mode,
            clientIP,
        }
        // 传递会话归属
        if (sessionContext?.sessionId) {
            requestPayload.sessionId = sessionContext.sessionId
            if (sessionContext.createConversation) {
                requestPayload.createConversation = true
            } else if (sessionContext.conversationId) {
                requestPayload.conversationId = sessionContext.conversationId
            }
        }

        try {
            const resp = await fetch('/api/chat', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(requestPayload),
                signal: abortRef.current.signal,
            })

            if (!resp.ok) {
                const errData = await resp.json().catch(() => ({ error: '请求失败' }))
                throw new Error(errData.error || `请求失败 (${resp.status})`)
            }

            setStatus('streaming')
            const reader = resp.body!.getReader()
            const decoder = new TextDecoder()
            let buffer = ''
            let isDone = false
            const collectedBlocks: ChatBlock[] = []
            let collectedText = ''
            let gotRealUsage = false

            while (!isDone) {
                const { done, value } = await reader.read()
                if (done) break
                buffer += decoder.decode(value, { stream: true })
                const lines = buffer.split('\n')
                buffer = lines.pop() || ''

                for (const line of lines) {
                    if (!line.trim()) continue
                    try {
                        const chunk = JSON.parse(line)
                        addChunk(chunk)
                        if (chunk.type === 'text') collectedText += chunk.content || ''
                        if (chunk.type === 'usage' && chunk.totalTokens > 0) {
                            applyUsageChunk(chunk)
                            gotRealUsage = true
                        }
                        collectedBlocks.push({
                            type: chunk.type, content: chunk.content || '',
                            toolCallId: chunk.toolCallId, toolName: chunk.toolName,
                            toolArgs: chunk.toolArgs, toolResult: chunk.toolResult,
                            isValid: chunk.isValid, resourceName: chunk.resourceName,
                            resourceUri: chunk.resourceUri, serverId: chunk.serverId,
                            isTruncated: chunk.isTruncated, previewChars: chunk.previewChars,
                            actionType: chunk.actionType, title: chunk.title,
                            stepIndex: chunk.stepIndex, status: chunk.status,
                            summary: chunk.summary, durationMs: chunk.durationMs,
                            runId: chunk.runId,
                        })
                        if (chunk.type === 'done') isDone = true
                    } catch { /* skip */ }
                    if (isDone) break
                }
                if (isDone) break
            }

            flushAndClear()

            if (!gotRealUsage) applyEstimate(updatedMessages, collectedText)
            const assistantMessage: ChatMessage = { role: 'assistant', content: collectedText, blocks: collectedBlocks }
            setMessages(prev => trimMsgs([...prev, assistantMessage]))
            setStreamingBlocks([])
            setStreamingText('')
            setStatus('idle')
        } catch (err: any) {
            flushAndClear()
            if (err.name === 'AbortError') { setStatus('idle'); return }
            setError(err.message || '未知错误')
            setStatus('error')
            setMessages(prev => prev.slice(0, -1))
        } finally {
            abortRef.current = null
        }
    }, [messages, status, addChunk, trimMsgs, enqueue, flush, flushAndClear, reset, applyUsageChunk, applyEstimate])

    // ─── 演示链路（无需 API Key）────────────────────────
    const runDemo = useCallback(async (endpoint: string, userText: string) => {
        if (status === 'loading' || status === 'streaming') return
        if (abortRef.current) abortRef.current.abort()
        abortRef.current = new AbortController()

        setError(null)
        setStatus('loading')
        setStreamingBlocks([])
        setStreamingText('')
        reset()

        const userMessage: ChatMessage = { role: 'user', content: userText }
        setMessages(prev => [...prev, userMessage])

        try {
            const resp = await fetch(endpoint, { method: 'POST', signal: abortRef.current.signal })
            if (!resp.ok) {
                const errData = await resp.json().catch(() => ({ error: '演示请求失败' }))
                throw new Error(errData.error || `演示请求失败 (${resp.status})`)
            }

            setStatus('streaming')
            const reader = resp.body!.getReader()
            const decoder = new TextDecoder()
            let buffer = ''
            let isDone = false
            const collectedBlocks: ChatBlock[] = []
            let collectedText = ''
            let gotRealUsage = false

            while (!isDone) {
                const { done, value } = await reader.read()
                if (done) break
                buffer += decoder.decode(value, { stream: true })
                const lines = buffer.split('\n')
                buffer = lines.pop() || ''
                for (const line of lines) {
                    if (!line.trim()) continue
                    try {
                        const chunk = JSON.parse(line)
                        addChunk(chunk)
                        if (chunk.type === 'text') collectedText += chunk.content || ''
                        if (chunk.type === 'usage' && chunk.totalTokens > 0) {
                            applyUsageChunk(chunk)
                            gotRealUsage = true
                        }
                        collectedBlocks.push({
                            type: chunk.type, content: chunk.content || '',
                            toolCallId: chunk.toolCallId, toolName: chunk.toolName,
                            toolArgs: chunk.toolArgs, toolResult: chunk.toolResult,
                            isValid: chunk.isValid, resourceName: chunk.resourceName,
                            resourceUri: chunk.resourceUri, serverId: chunk.serverId,
                            isTruncated: chunk.isTruncated, previewChars: chunk.previewChars,
                            actionType: chunk.actionType, title: chunk.title,
                            stepIndex: chunk.stepIndex, status: chunk.status,
                            summary: chunk.summary, durationMs: chunk.durationMs,
                            runId: chunk.runId,
                        })
                        if (chunk.type === 'done') isDone = true
                    } catch { /* skip */ }
                    if (isDone) break
                }
                if (isDone) break
            }

            flushAndClear()
            if (!gotRealUsage) applyEstimate([...messages, userMessage], collectedText)
            const assistantMessage: ChatMessage = { role: 'assistant', content: collectedText, blocks: collectedBlocks }
            setMessages(prev => trimMsgs([...prev, assistantMessage]))
            setStreamingBlocks([])
            setStreamingText('')
            setStatus('idle')
        } catch (err: any) {
            flushAndClear()
            if (err.name === 'AbortError') { setStatus('idle'); return }
            setError(err.message || '演示链路请求失败')
            setStatus('error')
            setMessages(prev => prev.slice(0, -1))
        } finally {
            abortRef.current = null
        }
    }, [status, addChunk, trimMsgs, reset, enqueue, flush, flushAndClear, applyUsageChunk, applyEstimate, messages])

    const demoStream = useCallback(() => runDemo('/api/demo', '演示推理链路：查询北京天气'), [runDemo])
    const demoVizStream = useCallback(() => runDemo('/api/demo/viz', '演示对话可视化：DNS 工作原理'), [runDemo])

    const cancelStream = useCallback(() => {
        if (abortRef.current) { abortRef.current.abort(); abortRef.current = null }
        flushAndClear()
        setStatus('idle')
    }, [flushAndClear])

    const regenerate = useCallback(() => {
        if (status === 'loading' || status === 'streaming') return
        let idx = -1
        for (let i = messages.length - 1; i >= 0; i--) {
            if (messages[i].role === 'user') { idx = i; break }
        }
        if (idx === -1) { setError('没有找到可重新生成的消息'); return }
        const userMsg = messages[idx]
        const remaining = messages.slice(0, idx)
        setMessages(remaining)
        return { text: userMsg.content, files: userMsg.files || [] }
    }, [messages, status])

    const retry = useCallback(() => {
        const lastMsg = messages[messages.length - 1]
        if (lastMsg && lastMsg.role === 'user') {
            const text = lastMsg.content
            const files = lastMsg.files || []
            setMessages(prev => prev.slice(0, -1))
            setError(null)
            return { text, files }
        }
        return null
    }, [messages])

    return {
        messages, status, error, isStreaming,
        streamingBlocks, streamingText, tokenUsage,
        sendMessage, cancelStream, regenerate, retry, demoStream, demoVizStream,
        hydrate, clearToDraft, setStatus,
    }
}
