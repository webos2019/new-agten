// ─── 对话可视化脚本：解析 + 校验 ─────────────────────────
// 思路借鉴 drawcast：AI 只写「说什么 + 画什么」的小脚本，渲染器负责布局和手绘。
// 关键简化：用网格坐标 col/row 代替像素，AI 不会画歪，前端自动布局。

export type VizNodeType = 'box' | 'ellipse' | 'diamond' | 'text'
export type VizKind = 'flow' | 'timeline' | 'compare' | 'chart' | 'tree' | string

export interface VizNode {
  id: string
  label: string
  type?: VizNodeType
  col?: number
  row?: number
  color?: string
}

export interface VizEdge {
  from: string
  to: string
  label?: string
  dashed?: boolean
  send?: boolean
  color?: string
}

export interface VizStep {
  say: string
  nodes?: VizNode[]
  edges?: VizEdge[]
  highlight?: string[]
  remove?: string[]
}

export interface VizScript {
  viz: 1
  kind: VizKind
  title: string
  steps: VizStep[]
}

const VIZ_RE = /```viz\s*\n?([\s\S]*?)```/g

export interface VizParseResult {
  segments: Array<{ kind: 'text'; text: string } | { kind: 'viz'; script: VizScript; raw: string }>
}

/** 把一段回复文本切成「普通文字」和「可视化脚本」交替的片段。 */
export function splitViz(text: string): VizParseResult {
  const segments: VizParseResult['segments'] = []
  let last = 0
  VIZ_RE.lastIndex = 0
  let m: RegExpExecArray | null
  while ((m = VIZ_RE.exec(text)) !== null) {
    if (m.index > last) segments.push({ kind: 'text', text: text.slice(last, m.index) })
    const raw = m[1]
    try {
      const script = JSON.parse(raw) as VizScript
      segments.push({ kind: 'viz', script, raw })
    } catch {
      segments.push({ kind: 'text', text: m[0] })
    }
    last = m.index + m[0].length
  }
  if (last < text.length) segments.push({ kind: 'text', text: text.slice(last) })
  return { segments }
}

export interface VizValidation {
  ok: boolean
  error?: string
  script?: VizScript
}

/** 校验脚本结构 + 引用完整性（借鉴 drawcast 的 snapshot 检查环节）。 */
export function validateViz(value: unknown): VizValidation {
  if (!value || typeof value !== 'object') return { ok: false, error: '脚本不是对象' }
  const s = value as VizScript
  if (s.viz !== 1) return { ok: false, error: '缺少 viz: 1 标记' }
  if (!Array.isArray(s.steps) || s.steps.length === 0) return { ok: false, error: 'steps 必须是非空数组' }
  if (s.steps.length > 12) return { ok: false, error: 'steps 最多 12 步' }

  const known = new Set<string>(['__start', '__end'])
  for (let i = 0; i < s.steps.length; i++) {
    const step = s.steps[i]
    if (!step || typeof step !== 'object') return { ok: false, error: `第 ${i + 1} 步格式错误` }
    if (typeof step.say !== 'string') return { ok: false, error: `第 ${i + 1} 步缺少 say` }

    const nodes = step.nodes || []
    if (!Array.isArray(nodes)) return { ok: false, error: `第 ${i + 1} 步 nodes 必须是数组` }
    if (nodes.length > 12) return { ok: false, error: `第 ${i + 1} 步节点过多（最多 12）` }
    for (const n of nodes) {
      if (!n.id || typeof n.id !== 'string') return { ok: false, error: `第 ${i + 1} 步节点缺少 id` }
      if (known.has(n.id)) return { ok: false, error: `节点 id 重复: ${n.id}` }
      if (typeof n.label !== 'string') return { ok: false, error: `节点 ${n.id} 缺少 label` }
      if (n.col != null && (n.col < 0 || n.col > 5)) return { ok: false, error: `节点 ${n.id} 的 col 越界（0-5）` }
      if (n.row != null && (n.row < 0 || n.row > 4)) return { ok: false, error: `节点 ${n.id} 的 row 越界（0-4）` }
      known.add(n.id)
    }

    const edges = step.edges || []
    if (!Array.isArray(edges)) return { ok: false, error: `第 ${i + 1} 步 edges 必须是数组` }
    for (const e of edges) {
      if (!e.from || !e.to) return { ok: false, error: `第 ${i + 1} 步箭头缺少 from/to` }
      if (!known.has(e.from)) return { ok: false, error: `箭头起点 ${e.from} 尚未出现` }
      if (!known.has(e.to)) return { ok: false, error: `箭头终点 ${e.to} 尚未出现` }
    }

    for (const id of step.highlight || []) {
      if (!known.has(id)) return { ok: false, error: `高亮目标 ${id} 不存在` }
    }
    for (const id of step.remove || []) {
      if (!known.has(id)) return { ok: false, error: `移除目标 ${id} 不存在` }
      known.delete(id)
    }
  }
  return { ok: true, script: s }
}

/** 计算展示到第 stepIndex 步时，画布上应有哪些节点和箭头。 */
export interface VisibleState {
  nodes: VizNode[]
  edges: VizEdge[]
  highlight: string[]
  caption: string
  stepNo: number
}

export function buildVisible(script: VizScript, stepIndex: number): VisibleState {
  const nodes = new Map<string, VizNode>()
  const edges: VizEdge[] = []
  const upto = Math.min(stepIndex, script.steps.length - 1)
  for (let i = 0; i <= upto; i++) {
    const step = script.steps[i]
    for (const n of step.nodes || []) nodes.set(n.id, n)
    for (const id of step.remove || []) nodes.delete(id)
    for (const e of step.edges || []) {
      if (nodes.has(e.from) && nodes.has(e.to)) edges.push(e)
    }
  }
  const current = script.steps[Math.max(0, upto)]
  return {
    nodes: Array.from(nodes.values()),
    edges,
    highlight: current?.highlight || [],
    caption: current?.say || '',
    stepNo: upto + 1,
  }
}

/** 自动布局：col/row 网格 → 像素坐标。kind 决定默认方向。 */
export interface LaidNode extends VizNode {
  cx: number
  cy: number
  x: number
  y: number
  w: number
  h: number
}

export interface VizLayout {
  nodes: LaidNode[]
  width: number
  height: number
}

const NODE_W = 180
const NODE_H = 76
const COL_W = 240
const ROW_H = 130
const PAD_X = 44
const PAD_Y = 40

export function layoutNodes(nodes: VizNode[], kind: VizKind): VizLayout {
  let maxCol = 0
  let maxRow = 0
  const autoIndex = { n: 0 }
  const horizontal = kind !== 'tree'

  nodes.forEach((n) => {
    let col = n.col
    let row = n.row
    if (col == null || row == null) {
      const i = autoIndex.n++
      if (horizontal) {
        col = col ?? i % 4
        row = row ?? Math.floor(i / 4)
      } else {
        col = col ?? Math.floor(i / 3)
        row = row ?? i % 3
      }
    }
    maxCol = Math.max(maxCol, col)
    maxRow = Math.max(maxRow, row)
  })

  const laid = nodes.map((n): LaidNode => {
    let col = n.col
    let row = n.row
    if (col == null || row == null) {
      const i = nodes.indexOf(n)
      if (horizontal) {
        col = col ?? i % 4
        row = row ?? Math.floor(i / 4)
      } else {
        col = col ?? Math.floor(i / 3)
        row = row ?? i % 3
      }
    }
    const cx = PAD_X + col * COL_W + NODE_W / 2
    const cy = PAD_Y + row * ROW_H + NODE_H / 2
    return { ...n, col, row, cx, cy, x: cx - NODE_W / 2, y: cy - NODE_H / 2, w: NODE_W, h: NODE_H }
  })

  return {
    nodes: laid,
    width: PAD_X * 2 + maxCol * COL_W + NODE_W,
    height: PAD_Y * 2 + maxRow * ROW_H + NODE_H + 26,
  }
}

export const VIZ_COLORS: Record<string, { stroke: string; fill: string }> = {
  blue: { stroke: '#1971c2', fill: '#a5d8ff' },
  teal: { stroke: '#0c8599', fill: '#99e9f2' },
  green: { stroke: '#2b8a3e', fill: '#b2f2bb' },
  amber: { stroke: '#e67700', fill: '#ffec99' },
  red: { stroke: '#c92a2a', fill: '#ffc9c9' },
  violet: { stroke: '#6741d9', fill: '#d0bfff' },
  gray: { stroke: '#495057', fill: '#e9ecef' },
}

export function vizColor(name?: string) {
  return VIZ_COLORS[name || 'blue'] || VIZ_COLORS.blue
}
