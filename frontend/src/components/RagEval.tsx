/**
 * RAG 三元组评估视图
 * - 调 POST /api/kb/eval (主框架) 或 /api/kb/lc/eval (LangChain 链路)
 * - 展示三维汇总指标 (上下文相关性 / 忠实度 / 答案相关性) + 受控回答率
 * - 逐条用例明细: 三元组评分 + gate + 答案预览
 */
import { useState } from 'react'

type Dim = { score: number; reason: string }
type CaseResult = {
    question: string
    answer: string
    gate: string
    grounded: boolean
    elapsedMs?: number
    contextRelevance: Dim
    faithfulness: Dim
    answerRelevance: Dim
}
type EvalSummary = {
    caseCount: number
    avgContextRelevance: number
    avgFaithfulness: number
    avgAnswerRelevance: number
    groundedRate: number
    engine?: string
}
type EvalResponse = { summary: EvalSummary; results: CaseResult[] }

type Engine = 'lc' | 'primary'

const scoreClass = (s: number): string => {
    if (s < 0) return 'text-gray-400'
    if (s >= 4) return 'text-green-600 dark:text-green-400'
    if (s >= 3) return 'text-yellow-600 dark:text-yellow-400'
    return 'text-red-600 dark:text-red-400'
}

const DEFAULT_QUESTIONS = '大赛奖金是多少？\n报名截止日期是什么时候？\n主办方是谁？'

const RagEval = ({ sessionId }: { sessionId: string }) => {
    const [sid, setSid] = useState(sessionId)
    const [questions, setQuestions] = useState(DEFAULT_QUESTIONS)
    const [engine, setEngine] = useState<Engine>('lc')
    const [loading, setLoading] = useState(false)
    const [error, setError] = useState('')
    const [data, setData] = useState<EvalResponse | null>(null)

    const run = async () => {
        const qs = questions.trim().split('\n').map(s => s.trim()).filter(Boolean)
        if (!qs.length) { setError('请至少输入一个问题'); return }
        setLoading(true); setError(''); setData(null)
        try {
            const resp = await fetch(`/api/kb/${engine === 'lc' ? 'lc/eval' : 'eval'}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ sessionId: sid, questions: qs, topK: 5 }),
            })
            const json = await resp.json()
            if (!resp.ok) throw new Error(json.detail || `HTTP ${resp.status}`)
            setData(json)
        } catch (e: any) {
            setError(e.message || '评估请求失败')
        } finally {
            setLoading(false)
        }
    }

    return (
        <div className="flex-1 overflow-auto p-4">
            <div className="mx-auto max-w-4xl space-y-4">
                <h2 className="text-lg font-semibold">🧪 RAG 三元组评估</h2>
                <p className="text-xs text-gray-500">
                    LLM-as-judge 三维评分（0-5 分）：上下文相关性（检索质量）· 忠实度（是否幻觉）· 答案相关性（端到端效果）
                </p>

                {/* 控制区 */}
                <div className="space-y-2">
                    <div className="flex flex-wrap items-center gap-3">
                        <label className="flex items-center gap-1 text-sm">
                            <span className="text-gray-500">Session:</span>
                            <input
                                className="rounded border px-2 py-1 text-sm"
                                value={sid}
                                onChange={e => setSid(e.target.value)}
                            />
                        </label>
                        <div className="mode-selector flex overflow-hidden rounded-md">
                            <button
                                className={`mode-btn px-3 py-1.5 text-xs ${engine === 'lc' ? 'active' : ''}`}
                                onClick={() => setEngine('lc')}
                            >LangChain</button>
                            <button
                                className={`mode-btn px-3 py-1.5 text-xs ${engine === 'primary' ? 'active' : ''}`}
                                onClick={() => setEngine('primary')}
                            >主框架</button>
                        </div>
                    </div>
                    <textarea
                        className="w-full rounded border p-2 font-mono text-sm"
                        rows={5}
                        value={questions}
                        onChange={e => setQuestions(e.target.value)}
                        placeholder="每行一个测试问题"
                    />
                    <button
                        className="action-btn rounded-md px-4 py-1.5 text-sm disabled:opacity-50"
                        onClick={run}
                        disabled={loading}
                    >
                        {loading ? '评估中…（每个问题需 3 次 LLM 评分，请稍候）' : '▶ 运行评估'}
                    </button>
                </div>

                {error && (
                    <div className="rounded border border-red-300 bg-red-50 p-2 text-sm text-red-700 dark:bg-red-900/20 dark:text-red-300">
                        {error}
                    </div>
                )}

                {/* 汇总卡片 */}
                {data && (
                    <>
                        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                            {([
                                { label: '上下文相关性', v: data.summary.avgContextRelevance, pct: false },
                                { label: '忠实度', v: data.summary.avgFaithfulness, pct: false },
                                { label: '答案相关性', v: data.summary.avgAnswerRelevance, pct: false },
                                { label: '受控回答率', v: data.summary.groundedRate, pct: true },
                            ] as const).map(m => (
                                <div key={m.label} className="rounded border p-3 text-center">
                                    <div className="text-xs text-gray-500">{m.label}</div>
                                    <div className={`text-xl font-semibold ${scoreClass(m.pct ? m.v * 5 : m.v)}`}>
                                        {m.pct ? `${(m.v * 100).toFixed(0)}%` : m.v.toFixed(2)}
                                    </div>
                                </div>
                            ))}
                        </div>

                        {/* 明细表 */}
                        <div className="overflow-x-auto">
                            <table className="w-full border-collapse text-sm">
                                <thead>
                                    <tr className="bg-gray-100 text-left dark:bg-gray-800">
                                        <th className="border p-1.5">问题 / 答案</th>
                                        <th className="border p-1.5 text-center" title="上下文相关性">检索</th>
                                        <th className="border p-1.5 text-center" title="忠实度">忠实</th>
                                        <th className="border p-1.5 text-center" title="答案相关性">相关</th>
                                        <th className="border p-1.5 text-center">gate</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {data.results.map((r, i) => (
                                        <tr key={i}>
                                            <td className="border p-1.5">
                                                <div className="font-medium">{r.question}</div>
                                                <div className="mt-0.5 line-clamp-2 text-xs text-gray-500">{r.answer}</div>
                                            </td>
                                            {[r.contextRelevance, r.faithfulness, r.answerRelevance].map((d, j) => (
                                                <td key={j} className={`border p-1.5 text-center ${scoreClass(d.score)}`} title={d.reason}>
                                                    <div className="font-semibold">{d.score}</div>
                                                    <div className="max-w-[120px] truncate text-[10px] text-gray-400">{d.reason}</div>
                                                </td>
                                            ))}
                                            <td className="border p-1.5 text-center text-xs">{r.gate}</td>
                                        </tr>
                                    ))}
                                </tbody>
                            </table>
                        </div>
                    </>
                )}
            </div>
        </div>
    )
}

export default RagEval
