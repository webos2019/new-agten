import React, { useMemo } from 'react'
import type { ChatMessage } from '../types'

interface Props {
    messages: ChatMessage[]
    isStreaming: boolean
    collapsed: boolean
    onToggleCollapse: () => void
}

interface ArtifactItem {
    key: string
    kind: 'video' | 'image'
    name: string
    url: string
    meta: string
}

interface FileItem {
    key: string
    name: string
    size: number
    type: string
}

function formatSize(bytes: number): string {
    if (!bytes) return '-'
    if (bytes < 1024) return bytes + ' B'
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB'
    return (bytes / 1024 / 1024).toFixed(1) + ' MB'
}

/** 从会话消息里抽出 drawcast 产物（视频 / 预览图）与上传的附件 */
function collect(messages: ChatMessage[]): { artifacts: ArtifactItem[]; files: FileItem[] } {
    const artifacts: ArtifactItem[] = []
    const seenArtifact = new Set<string>()
    const files: FileItem[] = []
    const seenFile = new Set<string>()

    for (const msg of messages) {
        for (const f of msg.files || []) {
            const key = `${f.name}:${f.size}`
            if (seenFile.has(key)) continue
            seenFile.add(key)
            files.push({ key, name: f.name, size: f.size, type: f.type })
        }

        for (const block of msg.blocks || []) {
            if (block.type !== 'tool_result' || !block.toolResult) continue
            let parsed: any
            try {
                parsed = JSON.parse(block.toolResult)
            } catch {
                continue
            }
            if (!parsed || typeof parsed !== 'object') continue

            if (typeof parsed.video === 'string' && parsed.video) {
                if (!seenArtifact.has(parsed.video)) {
                    seenArtifact.add(parsed.video)
                    const parts: string[] = []
                    if (parsed.steps) parts.push(`${parsed.steps} 步`)
                    if (parsed.durationSeconds) parts.push(`${parsed.durationSeconds}s`)
                    artifacts.push({
                        key: parsed.video,
                        kind: 'video',
                        name: '白板讲解视频',
                        url: parsed.video,
                        meta: parts.join(' · ') || 'MP4',
                    })
                }
            }

            if (typeof parsed.preview === 'string' && parsed.preview) {
                if (!seenArtifact.has(parsed.preview)) {
                    seenArtifact.add(parsed.preview)
                    artifacts.push({
                        key: parsed.preview,
                        kind: 'image',
                        name: '分镜布局预览',
                        url: parsed.preview,
                        meta: 'PNG',
                    })
                }
            }
        }
    }

    return { artifacts, files }
}

const ArtifactPanel: React.FC<Props> = ({ messages, isStreaming, collapsed, onToggleCollapse }) => {
    const { artifacts, files } = useMemo(() => collect(messages), [messages])

    if (collapsed) {
        return (
            <aside className="artifact-panel-collapsed flex flex-col items-center gap-3 border-l border-[var(--cyan-border)] bg-[var(--bg-surface)] py-3">
                <button
                    className="flex h-8 w-8 items-center justify-center rounded-lg border border-[var(--cyan-border)] text-[var(--text-secondary)] transition-all hover:border-[var(--cyan-border-bright)] hover:text-[var(--cyan)]"
                    onClick={onToggleCollapse}
                    title="展开产物面板"
                >
                    <svg fill="none" stroke="currentColor" viewBox="0 0 24 24" width="16" height="16">
                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 6h16M4 12h16M4 18h16" />
                    </svg>
                </button>
                <span className="text-[10px] text-[var(--text-muted)]" style={{ writingMode: 'vertical-rl' }}>
                    产物 {artifacts.length + files.length > 0 ? `(${artifacts.length + files.length})` : ''}
                </span>
            </aside>
        )
    }

    return (
        <aside className="artifact-panel flex flex-col border-l border-[var(--cyan-border)] bg-gradient-to-b from-[var(--bg-surface)] to-[var(--bg-base)]">
            {/* 头部 */}
            <div className="flex items-center justify-between border-b border-[var(--cyan-border)] px-3 py-3">
                <div className="flex items-center gap-2">
                    <span className="text-xs font-medium text-[var(--text-primary)]">产物与附件</span>
                    <span className="rounded-full border border-[var(--cyan-border)] px-1.5 py-0.5 text-[10px] text-[var(--text-muted)]">
                        {artifacts.length + files.length}
                    </span>
                </div>
                <button
                    className="flex h-7 w-7 items-center justify-center rounded-lg border border-transparent text-[var(--text-muted)] transition-all hover:border-[var(--cyan-border)] hover:text-[var(--cyan)]"
                    onClick={onToggleCollapse}
                    title="收起产物面板"
                >
                    <svg fill="none" stroke="currentColor" viewBox="0 0 24 24" width="14" height="14">
                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M13 5l7 7-7 7M6 5l7 7-7 7" />
                    </svg>
                </button>
            </div>

            <div className="flex-1 overflow-y-auto px-3 py-3" style={{ scrollbarWidth: 'thin' }}>
                {artifacts.length === 0 && files.length === 0 ? (
                    <div className="mt-10 flex flex-col items-center gap-2 text-center">
                        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24" width="28" height="28" className="text-[var(--text-muted)] opacity-50">
                            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M4 7a2 2 0 012-2h3l2 2h7a2 2 0 012 2v8a2 2 0 01-2 2H6a2 2 0 01-2-2V7z" />
                        </svg>
                        <div className="text-[11px] leading-5 text-[var(--text-muted)]">
                            还没有产物
                            <br />
                            生成的视频、预览图和上传的附件会出现在这里
                        </div>
                    </div>
                ) : (
                    <>
                        {/* 生成内容 */}
                        {artifacts.length > 0 && (
                            <section className="mb-4">
                                <div className="artifact-section-title">生成内容 · {artifacts.length}</div>
                                <div className="flex flex-col gap-2">
                                    {artifacts.map((item) => (
                                        <a
                                            key={item.key}
                                            className="artifact-card group block overflow-hidden rounded-lg border border-[var(--cyan-border)] bg-[rgba(75,96,124,0.04)] no-underline transition-all hover:border-[var(--cyan-border-bright)]"
                                            href={item.url}
                                            target="_blank"
                                            rel="noreferrer"
                                        >
                                            {item.kind === 'video' ? (
                                                <div className="artifact-thumb flex items-center justify-center bg-[rgba(75,96,124,0.10)]">
                                                    <svg fill="currentColor" viewBox="0 0 24 24" width="22" height="22" className="text-[var(--cyan)] opacity-80">
                                                        <path d="M8 5v14l11-7z" />
                                                    </svg>
                                                </div>
                                            ) : (
                                                <img className="artifact-thumb object-cover" src={item.url} alt={item.name} loading="lazy" />
                                            )}
                                            <div className="px-2.5 py-2">
                                                <div className="truncate text-[11px] text-[var(--text-primary)]">{item.name}</div>
                                                <div className="mt-0.5 text-[10px] text-[var(--text-muted)]">{item.meta}</div>
                                            </div>
                                        </a>
                                    ))}
                                </div>
                            </section>
                        )}

                        {/* 附件 */}
                        {files.length > 0 && (
                            <section>
                                <div className="artifact-section-title">附件 · {files.length}</div>
                                <div className="flex flex-col gap-1">
                                    {files.map((f) => (
                                        <div
                                            key={f.key}
                                            className="flex items-center gap-2 rounded-lg border border-transparent px-2 py-1.5 transition-all hover:border-[var(--cyan-border)] hover:bg-[rgba(75,96,124,0.04)]"
                                            title={f.name}
                                        >
                                            <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded border border-[var(--cyan-border)] text-[9px] uppercase text-[var(--text-secondary)]">
                                                {f.type || 'txt'}
                                            </span>
                                            <div className="min-w-0 flex-1">
                                                <div className="truncate text-[11px] text-[var(--text-primary)]">{f.name}</div>
                                                <div className="text-[10px] text-[var(--text-muted)]">{formatSize(f.size)}</div>
                                            </div>
                                        </div>
                                    ))}
                                </div>
                            </section>
                        )}
                    </>
                )}

                {isStreaming && (
                    <div className="mt-4 flex items-center gap-2 text-[10px] text-[var(--text-muted)]">
                        <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-[var(--cyan)]" />
                        正在生成，产物会在完成后出现
                    </div>
                )}
            </div>
        </aside>
    )
}

export default ArtifactPanel
