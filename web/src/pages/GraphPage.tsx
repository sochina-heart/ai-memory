import { useCallback, useEffect, useRef, useState } from 'react'
import { errorText, isAbort, loadGraphView } from '../api.ts'
import { Banner } from '../components/Banner.tsx'
import { EntityAdminPanel } from '../components/EntityAdminPanel.tsx'
import { Button } from '../components/ui/Button.tsx'
import { useSession } from '../session.tsx'

type Row = (string | null)[]

type NodeInfo = { name: string; summary: string; degree: number; facts: string[] }

type VisDataSet = {
  update: (items: unknown[]) => void
}

type VisNetworkInstance = {
  destroy: () => void
  fit: (options?: { animation?: boolean }) => void
  once: (event: string, handler: () => void) => void
  on: (event: string, handler: (params: { nodes?: string[] }) => void) => void
  setOptions: (options: Record<string, unknown>) => void
  selectNodes: (ids: string[]) => void
  unselectAll: () => void
}

type VisNamespace = {
  Network: new (container: HTMLElement, data: unknown, options: unknown) => VisNetworkInstance
  DataSet: new (items: unknown[]) => VisDataSet
}

const VIS_URL = 'https://unpkg.com/vis-network@9.1.9/standalone/umd/vis-network.min.js'
const VIS_INTEGRITY = 'sha384-yxKDWWf0wwdUj/gPeuL11czrnKFQROnLgY8ll7En9NYoXibgg3C6NK/UDHNtUgWJ'

function shortName(name: string): string {
  return name.length > 18 ? `${name.slice(0, 18)}…` : name
}

let visPromise: Promise<VisNamespace> | null = null

function loadVis(): Promise<VisNamespace> {
  if (visPromise) return visPromise
  visPromise = new Promise((resolve, reject) => {
    const ready = (window as unknown as { vis?: VisNamespace }).vis
    if (ready) {
      resolve(ready)
      return
    }
    const script = document.createElement('script')
    script.src = VIS_URL
    script.integrity = VIS_INTEGRITY
    script.crossOrigin = 'anonymous'
    script.async = true
    script.onload = () => {
      const namespace = (window as unknown as { vis?: VisNamespace }).vis
      if (namespace) resolve(namespace)
      else reject(new Error('vis-network 已加载但没有挂到 window.vis'))
    }
    script.onerror = () => {
      visPromise = null
      reject(new Error('vis-network 加载失败，检查外网或 CDN 可用性'))
    }
    document.head.appendChild(script)
  })
  return visPromise
}

export function GraphPage() {
  const { token } = useSession()
  const [limit, setLimit] = useState('100')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [note, setNote] = useState('')
  const [stat, setStat] = useState<{ nodes: number; edges: number } | null>(null)
  const [showLabels, setShowLabels] = useState(true)
  const [picked, setPicked] = useState<(NodeInfo & { id: string }) | null>(null)

  const mountRef = useRef<HTMLDivElement | null>(null)
  const networkRef = useRef<VisNetworkInstance | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const infoRef = useRef<Map<string, NodeInfo>>(new Map())
  const dataRef = useRef<VisDataSet | null>(null)

  const destroy = useCallback(() => {
    networkRef.current?.destroy()
    networkRef.current = null
    dataRef.current = null
  }, [])

  useEffect(
    () => () => {
      abortRef.current?.abort()
      destroy()
    },
    [destroy],
  )

  async function run() {
    if (!mountRef.current) return
    if (!token) {
      setError('先在左侧填写访问令牌')
      return
    }
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller

    setBusy(true)
    setError('')
    setNote('')
    setPicked(null)

    try {
      const vis = await loadVis()
      if (controller.signal.aborted) return
      const size = Math.max(10, Math.min(2000, Number(limit) || 200))
      const view = await loadGraphView(size, token, controller.signal)
      if (controller.signal.aborted) return

      const rows = view.rows ?? []
      if (!rows.length) {
        destroy()
        setStat(null)
        setNote('图库里还没有 Entity-[:RELATES_TO]->Entity 数据')
        return
      }
      render(vis, rows)
    } catch (reason) {
      if (isAbort(reason) || controller.signal.aborted) return
      destroy()
      setStat(null)
      setError(errorText(reason))
    } finally {
      if (!controller.signal.aborted) setBusy(false)
    }
  }


  function render(vis: VisNamespace, rows: Row[]) {
    const mount = mountRef.current
    if (!mount) return

    destroy()
    mount.innerHTML = ''

    const nodes = new Map<string, NodeInfo>()
    const edges: Record<string, unknown>[] = []

    rows.forEach((row, index) => {
      const [sid, sname, ssum, tid, tname, tsum, fact] = row
      if (!sid || !tid) return
      const source = nodes.get(sid) ?? { name: sname ?? sid, summary: ssum ?? '', degree: 0, facts: [] }
      const target = nodes.get(tid) ?? { name: tname ?? tid, summary: tsum ?? '', degree: 0, facts: [] }
      source.degree += 1
      target.degree += 1
      if (fact && source.facts.length < 8) source.facts.push(`${source.name} → ${target.name}：${fact}`)
      nodes.set(sid, source)
      nodes.set(tid, target)
      edges.push({
        id: `e${index}`,
        from: sid,
        to: tid,
        title: fact ?? 'RELATES_TO',
        arrows: 'to',
        color: { color: '#b7c7de', opacity: 0.9, highlight: '#4f8cff' },
        width: 1,
      })
    })

    const withLabels = showLabels
    const nodeItems = [...nodes.entries()].map(([id, node]) => ({
      id,
      label: withLabels ? shortName(node.name) : '',
      title: node.summary ? `${node.name}\n\n${node.summary}` : node.name,
      size: 12 + Math.min(14, Math.sqrt(node.degree) * 3),
      shape: 'dot',
      borderWidth: 2,
      color: { background: '#e8f0ff', border: '#4f8cff', highlight: { background: '#4f8cff', border: '#2f6fe0' } },
      font: { color: '#1f2a3d', size: 13, strokeWidth: 3, strokeColor: '#ffffff' },
    }))

    const nodeSet = new vis.DataSet(nodeItems)
    const network = new vis.Network(
      mount,
      { nodes: nodeSet, edges: new vis.DataSet(edges) },
      {
        physics: {
          stabilization: { enabled: true, iterations: 220, updateInterval: 25 },
          barnesHut: {
            gravitationalConstant: -9000,
            centralGravity: 0.25,
            springLength: 130,
            springConstant: 0.04,
            damping: 0.35,
            avoidOverlap: 0.25,
          },
        },
        edges: { smooth: { type: 'continuous', roundness: 0.3 }, selectionWidth: 2 },
        interaction: { hover: true, tooltipDelay: 120, navigationButtons: false, keyboard: true },
      },
    )

    network.on('click', (params) => {
      const id = params.nodes?.[0]
      const info = id ? nodes.get(id) : null
      setPicked(id && info ? { id, ...info } : null)
    })

    network.once('stabilizationIterationsDone', () => {
      network.setOptions({ physics: { enabled: false } })
    })
    window.setTimeout(() => network.setOptions({ physics: { enabled: false } }), 3000)

    networkRef.current = network
    dataRef.current = nodeSet
    infoRef.current = nodes
    setStat({ nodes: nodeItems.length, edges: edges.length })
  }

  function toggleLabels() {
    const next = !showLabels
    setShowLabels(next)
    const dataset = dataRef.current
    if (!dataset) return
    dataset.update(
      [...infoRef.current.entries()].map(([id, node]) => ({
        id,
        label: next ? shortName(node.name) : '',
      })),
    )
  }

  function fit() {
    networkRef.current?.fit({ animation: true })
  }

  function exportPng() {
    const canvas = mountRef.current?.querySelector('canvas')
    if (!canvas) return
    const link = document.createElement('a')
    link.download = 'graphiti-graph.png'
    link.href = canvas.toDataURL('image/png')
    link.click()
  }

  return (
    <div className="page wide graph-page">
      <section className="graph-toolbar">
        <label className="graph-toolbar-field">
          <span>节点上限</span>
          <input
            type="number"
            aria-label="节点上限"
            min={10}
            max={2000}
            step={10}
            value={limit}
            onChange={(event) => setLimit(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter') void run()
            }}
          />
        </label>
        <Button variant="primary" disabled={busy} onClick={() => void run()}>
          {busy ? '加载中…' : '加载图谱'}
        </Button>
        <div className="graph-toolbar-actions">
          <Button variant="default" size="sm" disabled={!stat} onClick={toggleLabels}>
            {showLabels ? '隐藏名称' : '显示名称'}
          </Button>
          <Button variant="default" size="sm" disabled={!stat} onClick={fit}>
            适配视图
          </Button>
          <Button variant="default" size="sm" disabled={!stat} onClick={exportPng}>
            导出 PNG
          </Button>
        </div>
      </section>

      {error ? <Banner tone="bad" text={error} /> : null}
      {note ? <Banner text={note} /> : null}

      <section className="graph-stage" aria-label="知识图谱画布">
        <header className="graph-stage-head">
          <div className="graph-stage-title">
            实体关系
            <span className="graph-stage-meta">
              {busy ? '加载中…' : stat ? `${stat.nodes} 节点 · ${stat.edges} 关系` : '未加载'}
            </span>
          </div>
          <span className="graph-stage-legend">RELATES_TO</span>
        </header>
        <div className="graph-canvas-wrap">
          <div ref={mountRef} className="graph-canvas" />
          {!stat && !busy ? (
            <div className="graph-empty">
              <svg viewBox="0 0 48 48" fill="none" aria-hidden="true">
                <circle cx="12" cy="14" r="5" />
                <circle cx="36" cy="12" r="5" />
                <circle cx="26" cy="36" r="5" />
                <path d="m16.5 15.5 15-2.5M14.5 18.5l9 13M33.5 16l-5.5 15.5" />
              </svg>
              <strong>尚未加载图谱</strong>
              <span>点上方「加载图谱」查看实体关系</span>
            </div>
          ) : null}
          {busy && !stat ? (
            <div className="graph-empty graph-loading">
              <span className="graph-spinner" aria-hidden="true" />
              <span>正在加载图谱…</span>
            </div>
          ) : null}
          {picked ? (
            <aside className="graph-picked">
              <div className="graph-picked-head">
                <b>{picked.name}</b>
                <button
                  type="button"
                  className="graph-picked-close"
                  onClick={() => {
                    setPicked(null)
                    networkRef.current?.unselectAll()
                  }}
                  aria-label="关闭"
                >
                  ×
                </button>
              </div>
              <p className="graph-picked-meta">{picked.degree} 条关系</p>
              {picked.summary ? <p className="graph-picked-summary">{picked.summary}</p> : null}
              {picked.facts.length ? (
                <ul className="graph-picked-facts">
                  {picked.facts.map((fact) => (
                    <li key={fact}>{fact}</li>
                  ))}
                </ul>
              ) : (
                <p className="graph-picked-meta">只有入边，没有发出的事实。</p>
              )}
            </aside>
          ) : null}
        </div>
      </section>

      <EntityAdminPanel
        sourceId={picked?.id ?? ''}
        sourceName={picked?.name ?? ''}
        onMerged={() => void run()}
      />
    </div>
  )
}
