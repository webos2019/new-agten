import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  buildVisible, layoutNodes, validateViz, vizColor,
  type VizScript, type LaidNode, type VizEdge,
} from '../lib/vizScript'

interface Props {
  script: VizScript
  /** 出现即自动播放（语音页用：AI 边念边画，不需要用户再点一下） */
  autoPlay?: boolean
}

const STEP_MS = 1700
/** 自动播放时长上限：到点停在当前进度，手动点播放不受此限制 */
const AUTO_PLAY_MS = 3000

// rough.js 通过 CDN 挂到 window（见 index.html），拿不到时降级为普通 SVG
function getRough(svg: SVGSVGElement): any | null {
  const r = (window as any).rough
  if (!r) return null
  return r.svg(svg)
}

/** 计算箭头从 from 边界到 to 边界的端点（避免线穿进盒子里） */
function edgeEnds(from: LaidNode, to: LaidNode): [number, number, number, number] {
  const dx = to.cx - from.cx
  const dy = to.cy - from.cy
  if (dx === 0 && dy === 0) return [from.cx, from.cy, to.cx, to.cy]
  const hw = from.w / 2 + 6
  const hh = from.h / 2 + 6
  const tw = to.w / 2 + 10
  const th = to.h / 2 + 10
  const scaleFrom = 1 / Math.max(Math.abs(dx) / hw, Math.abs(dy) / hh, 0.0001)
  const scaleTo = 1 / Math.max(Math.abs(dx) / tw, Math.abs(dy) / th, 0.0001)
  return [
    from.cx + dx * scaleFrom,
    from.cy + dy * scaleFrom,
    to.cx - dx * scaleTo,
    to.cy - dy * scaleTo,
  ]
}

const VizBoard: React.FC<Props> = ({ script, autoPlay = false }) => {
  const validation = useMemo(() => validateViz(script), [script])
  const total = validation.ok ? script.steps.length : 0
  const [step, setStep] = useState(0)
  const [playing, setPlaying] = useState(false)
  const [collapsed, setCollapsed] = useState(false)
  const svgRef = useRef<SVGSVGElement>(null)

  // perfect-freehand 是异步 CDN 模块，就绪后触发一次重绘
  const [pfReady, setPfReady] = useState(false)
  useEffect(() => {
    let tries = 0
    const check = () => {
      if ((window as any).__getStroke) setPfReady(true)
      else if (tries++ < 60) window.setTimeout(check, 100)
    }
    check()
  }, [])

  // 自动播放：借鉴 drawcast「旁白定节奏」，这里用固定节拍逐步推进
  useEffect(() => {
    if (!playing || !total) return
    const timer = window.setInterval(() => {
      setStep((s) => {
        if (s >= total - 1) {
          setPlaying(false)
          return s
        }
        return s + 1
      })
    }, STEP_MS)
    return () => window.clearInterval(timer)
  }, [playing, total])

  // autoPlay：首次拿到可用脚本就直接开画（只触发一次，避免重渲染把动画打回第一步）
  // fingerprint：脚本内容变了（切换会话 / 重新生成）要重置，否则同一 key 位置会沿用旧进度
  const autoStarted = useRef(false)
  const autoTimer = useRef<number | null>(null)
  const fingerprint = useMemo(() => JSON.stringify(script), [script])
  const lastFp = useRef(fingerprint)

  useEffect(() => {
    const changed = lastFp.current !== fingerprint
    if (changed) {
      lastFp.current = fingerprint
      autoStarted.current = false
      setStep(0)
      if (!autoPlay || !total) setPlaying(false)
    }
    if (!autoPlay || !total || autoStarted.current) return
    autoStarted.current = true
    setStep(0)
    setPlaying(true)
    // 自动播放跑满 AUTO_PLAY_MS 就暂停，停在已画到的步骤；
    // 手动点播放会清掉这个计时器，可以接着看完
    if (autoTimer.current) window.clearTimeout(autoTimer.current)
    autoTimer.current = window.setTimeout(() => {
      autoTimer.current = null
      setPlaying(false)
    }, AUTO_PLAY_MS)
    return () => {
      if (autoTimer.current) {
        window.clearTimeout(autoTimer.current)
        autoTimer.current = null
      }
    }
  }, [autoPlay, total, fingerprint])

  const visible = useMemo(
    () => (validation.ok ? buildVisible(script, step) : null),
    [validation.ok, script, step],
  )
  const layout = useMemo(
    () => (visible ? layoutNodes(visible.nodes, script.kind) : null),
    [visible, script.kind],
  )

  // 用 rough.js 手绘渲染（每次 step 变化重绘画布）
  useEffect(() => {
    const svg = svgRef.current
    if (!svg || !visible || !layout) return
    while (svg.firstChild) svg.removeChild(svg.firstChild)

    const rc = getRough(svg)
    const nodeMap = new Map(layout.nodes.map((n) => [n.id, n]))

    // ── 箭头（先画，位于节点下层）──
    for (const e of visible.edges as VizEdge[]) {
      const from = nodeMap.get(e.from)
      const to = nodeMap.get(e.to)
      if (!from || !to) continue
      const [x1, y1, x2, y2] = edgeEnds(from, to)
      const color = vizColor(e.color).stroke
      const opts: any = {
        stroke: color,
        strokeWidth: 2,
        roughness: 1.1,
        bowing: 1,
        seed: hashSeed(e.from + e.to),
      }
      if (e.dashed) opts.strokeLineDash = [8, 6]
      // 优先用 perfect-freehand 画带压感的笔迹箭头
      const pfLine = pfReady ? pfStroke([[x1, y1], [x2, y2]], color, false, 3.4) : null
      const line = pfLine || (rc
        ? rc.linearPath([[x1, y1], [x2, y2]], opts)
        : plainLine(x1, y1, x2, y2, color, e.dashed))
      svg.appendChild(line)

      // 箭头尖
      const angle = Math.atan2(y2 - y1, x2 - x1)
      const ah = document.createElementNS(SVG_NS, 'path')
      const a = 11
      const p1 = [x2 - a * Math.cos(angle - 0.4), y2 - a * Math.sin(angle - 0.4)]
      const p2 = [x2 - a * Math.cos(angle + 0.4), y2 - a * Math.sin(angle + 0.4)]
      ah.setAttribute('d', `M ${x2} ${y2} L ${p1[0]} ${p1[1]} L ${p2[0]} ${p2[1]} Z`)
      ah.setAttribute('fill', color)
      svg.appendChild(ah)

      // send：沿箭头跑的小圆点
      if (e.send) {
        const dot = document.createElementNS(SVG_NS, 'circle')
        dot.setAttribute('r', '5')
        dot.setAttribute('fill', color)
        const motion = document.createElementNS(SVG_NS, 'animateMotion')
        motion.setAttribute('dur', '1.1s')
        motion.setAttribute('repeatCount', 'indefinite')
        motion.setAttribute('path', `M ${x1} ${y1} L ${x2} ${y2}`)
        dot.appendChild(motion)
        svg.appendChild(dot)
      }

      // 箭头标签
      if (e.label) {
        const t = document.createElementNS(SVG_NS, 'text')
        t.setAttribute('x', String((x1 + x2) / 2))
        t.setAttribute('y', String((y1 + y2) / 2 - 8))
        t.setAttribute('text-anchor', 'middle')
        t.setAttribute('class', 'viz-edge-label')
        t.textContent = e.label
        svg.appendChild(t)
      }
    }

    // ── 节点 ──
    for (const n of layout.nodes) {
      const { stroke, fill } = vizColor(n.color)
      const isHi = visible!.highlight.includes(n.id)
      // 高亮节点几何放大 18%，从普通节点里"跳"出来
      const SCALE = 1.18
      const drawn: LaidNode = isHi && n.type !== 'text'
        ? { ...n, w: n.w * SCALE, h: n.h * SCALE, x: n.cx - (n.w * SCALE) / 2, y: n.cy - (n.h * SCALE) / 2 }
        : n
      // rough 只负责 hachure 填充；描边交给 perfect-freehand 画成带压感的笔迹
      const usePf = pfReady && n.type !== 'text'
      const common: any = {
        stroke: usePf ? 'transparent' : stroke,
        strokeWidth: isHi ? 3 : 2,
        roughness: 1.2,
        bowing: 1,
        fill: n.type === 'text' ? 'transparent' : fill,
        fillStyle: 'hachure',
        hachureGap: 9,          // 填充更稀疏，给粗描边让出层次
        fillWeight: 0.7,        // 斜线更细更淡
        seed: hashSeed(n.id),
      }
      let shape: SVGElement
      if (rc) {
        if (drawn.type === 'ellipse') shape = rc.ellipse(drawn.cx, drawn.cy, drawn.w, drawn.h, common)
        else if (drawn.type === 'diamond') shape = rc.polygon([[drawn.cx, drawn.y], [drawn.x + drawn.w, drawn.cy], [drawn.cx, drawn.y + drawn.h], [drawn.x, drawn.cy]], common)
        else if (drawn.type === 'text') shape = rc.linearPath([[drawn.x + 8, drawn.cy], [drawn.x + drawn.w - 8, drawn.cy]], { ...common, strokeWidth: 1, roughness: 0.6 })
        else shape = rc.rectangle(drawn.x, drawn.y, drawn.w, drawn.h, common)
      } else {
        shape = plainNode(drawn, stroke, fill)
      }
      shape.classList.add('viz-node-shape')
      if (isHi) shape.classList.add('viz-highlight')
      svg.appendChild(shape)

      // perfect-freehand 笔锋描边（闭合轮廓，笔迹首尾自然收笔）
      if (usePf) {
        const outline = nodeOutlinePoints(drawn)
        if (outline) {
          const pf = pfStroke(outline, stroke, true, isHi ? 5.2 : 4.2)
          if (pf) {
            if (isHi) pf.classList.add('viz-highlight')
            svg.appendChild(pf)
          }
        }
      }

      const t = document.createElementNS(SVG_NS, 'text')
      t.setAttribute('x', String(n.cx))
      t.setAttribute('y', String(n.cy + (n.type === 'text' ? -8 : 6)))
      t.setAttribute('text-anchor', 'middle')
      t.setAttribute('class', isHi ? 'viz-node-label viz-node-label-hi' : 'viz-node-label')
      t.textContent = n.label
      svg.appendChild(t)
    }
  }, [visible, layout, pfReady])

  if (!validation.ok) {
    return (
      <div className="viz-board viz-invalid">
        <div className="viz-board-head"><span className="viz-badge">⚠ 图表脚本错误</span></div>
        <div className="viz-error">{validation.error}</div>
      </div>
    )
  }

  const canPrev = step > 0
  const canNext = step < total - 1

  return (
    <div className={`viz-board ${collapsed ? 'viz-collapsed' : ''}`}>
      <div className="viz-board-head">
        <span className="viz-badge">🎨 可视化讲解</span>
        <span className="viz-title">{script.title || '图示'}</span>
        <div className="viz-head-actions">
          <span className="viz-kind">{kindLabel(script.kind)}</span>
          <button className="viz-mini-btn" onClick={() => setCollapsed((c) => !c)} title={collapsed ? '展开' : '收起'}>
            {collapsed ? '▸' : '▾'}
          </button>
        </div>
      </div>

      {!collapsed && (
        <>
          <div className="viz-canvas-wrap">
            <svg
              ref={svgRef}
              className="viz-canvas"
              viewBox={`0 0 ${layout?.width || 800} ${layout?.height || 360}`}
              preserveAspectRatio="xMidYMid meet"
              role="img"
              aria-label={script.title || '可视化图示'}
            />
          </div>

          <div className="viz-caption">
            <span className="viz-caption-step">{visible?.stepNo || 1}/{total}</span>
            <span className="viz-caption-text">{visible?.caption || ''}</span>
          </div>

          <div className="viz-controls">
            <button className="viz-btn" onClick={() => { setStep(0); setPlaying(false) }} title="从头开始">⏮</button>
            <button className="viz-btn" onClick={() => { setStep((s) => Math.max(0, s - 1)); setPlaying(false) }} disabled={!canPrev} title="上一步">◀</button>
            <button className="viz-btn viz-btn-play" onClick={() => {
              // 手动接管播放后，不再受自动播放 3 秒上限约束
              if (autoTimer.current) { window.clearTimeout(autoTimer.current); autoTimer.current = null }
              if (step >= total - 1) setStep(0)
              setPlaying((p) => !p)
            }} title={playing ? '暂停' : '播放'}>
              {playing ? '⏸ 暂停' : '▶ 播放'}
            </button>
            <button className="viz-btn" onClick={() => { setStep((s) => Math.min(total - 1, s + 1)); setPlaying(false) }} disabled={!canNext} title="下一步">▶</button>
            <div className="viz-dots">
              {script.steps.map((_, i) => (
                <button
                  key={i}
                  className={`viz-dot ${i === step ? 'active' : ''} ${i < step ? 'done' : ''}`}
                  onClick={() => { setStep(i); setPlaying(false) }}
                  title={`第 ${i + 1} 步`}
                />
              ))}
            </div>
          </div>
        </>
      )}
    </div>
  )
}

const SVG_NS = 'http://www.w3.org/2000/svg'

/**
 * perfect-freehand：把点序列变成有压感的笔迹 path。
 * 模块通过 CDN 动态导入挂到 window.__getStroke，拿不到时返回 null 走降级。
 */
function pfStroke(points: number[][], color: string, closed: boolean, size: number): SVGPathElement | null {
  const gs = (window as any).__getStroke
  if (!gs || !points || points.length < 2) return null
  try {
    const outline: number[][] = gs(points, {
      size,
      thinning: 0.72,       // 压感加强：起笔更重、收笔更尖
      smoothing: 0.55,
      streamline: 0.4,
      easing: (t: number) => Math.pow(Math.sin((t * Math.PI) / 2), 1.4),
      simulatePressure: true,
      last: closed,
    })
    if (!outline || outline.length < 3) return null
    // 把轮廓点连成平滑闭合 path（perfect-freehand 官方推荐的 midpoint 画法）
    let d = `M ${outline[0][0]} ${outline[0][1]} Q`
    for (let i = 0; i < outline.length; i++) {
      const [x0, y0] = outline[i]
      const [x1, y1] = outline[(i + 1) % outline.length]
      d += ` ${x0} ${y0} ${(x0 + x1) / 2} ${(y0 + y1) / 2}`
    }
    d += ' Z'
    const path = document.createElementNS(SVG_NS, 'path')
    path.setAttribute('d', d)
    path.setAttribute('fill', color)
    return path
  } catch {
    return null
  }
}

/** 生成节点的闭合轮廓点，供 perfect-freehand 画笔锋描边 */
function nodeOutlinePoints(n: LaidNode): number[][] | null {
  const pts: number[][] = []
  if (n.type === 'ellipse') {
    for (let i = 0; i <= 24; i++) {
      const a = (i / 24) * Math.PI * 2
      pts.push([n.cx + (n.w / 2) * Math.cos(a), n.cy + (n.h / 2) * Math.sin(a)])
    }
  } else if (n.type === 'diamond') {
    pts.push([n.cx, n.y], [n.x + n.w, n.cy], [n.cx, n.y + n.h], [n.x, n.cy], [n.cx, n.y])
  } else {
    // 矩形：从右上角附近起笔，顺时针一圈，末尾回到起点形成自然收笔
    const x = n.x, y = n.y, w = n.w, h = n.h
    pts.push(
      [x + 8, y], [x + w - 6, y],
      [x + w, y + 6], [x + w, y + h - 6],
      [x + w - 6, y + h], [x + 6, y + h],
      [x, y + h - 6], [x, y + 6],
      [x + 8, y],
    )
  }
  return pts
}

function hashSeed(s: string): number {
  let h = 0
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) % 100000
  return h
}

function plainLine(x1: number, y1: number, x2: number, y2: number, stroke: string, dashed?: boolean): SVGElement {
  const l = document.createElementNS(SVG_NS, 'line')
  l.setAttribute('x1', String(x1)); l.setAttribute('y1', String(y1))
  l.setAttribute('x2', String(x2)); l.setAttribute('y2', String(y2))
  l.setAttribute('stroke', stroke); l.setAttribute('stroke-width', '2')
  if (dashed) l.setAttribute('stroke-dasharray', '8 6')
  return l
}

function plainNode(n: LaidNode, stroke: string, fill: string): SVGElement {
  const r = document.createElementNS(SVG_NS, 'rect')
  r.setAttribute('x', String(n.x)); r.setAttribute('y', String(n.y))
  r.setAttribute('width', String(n.w)); r.setAttribute('height', String(n.h))
  r.setAttribute('rx', '8')
  r.setAttribute('stroke', stroke); r.setAttribute('stroke-width', '2')
  r.setAttribute('fill', n.type === 'text' ? 'transparent' : fill)
  return r
}

function kindLabel(kind: string): string {
  const map: Record<string, string> = {
    flow: '流程图', timeline: '时间线', compare: '对比图', chart: '图表', tree: '结构树',
  }
  return map[kind] || kind || '图示'
}

export default VizBoard
