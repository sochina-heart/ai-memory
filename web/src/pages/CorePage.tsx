import { useCallback, useEffect, useState } from 'react'
import { errorText, isAbort, loadCore, postTool } from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { ConfirmDialog } from '../components/ConfirmDialog.tsx'
import { CopyButton } from '../components/CopyButton.tsx'
import { HoverText } from '../components/HoverText.tsx'
import { ProjectField } from '../components/ProjectField.tsx'
import { VersionDialog } from '../components/VersionDialog.tsx'
import { Button } from '../components/ui/Button.tsx'
import { CORE_CATEGORIES, SLOT_LABELS, SLOTS, type SlotName } from '../constants.ts'
import { useDraftParam } from '../draft.ts'
import { codePointLength, formatStamp, summarizeWrite, truncateText } from '../format.ts'
import { useRoute } from '../route.tsx'
import { useSession } from '../session.tsx'
import type { CoreView, MemoryItem } from '../types.ts'

type HistoryRow = { item: MemoryItem; mark: '当前' | '已替换' | '已清空' }

type ConfirmState = {
  title: string
  body: string
  confirmLabel: string
  danger?: boolean
  run: () => Promise<Record<string, unknown>>
}

function markSlot(items: MemoryItem[]): HistoryRow[] {
  const hasCurrent = items.some((item) => item.active !== false)
  return items.map((item, index) => ({
    item,
    mark: item.active !== false ? '当前' : !hasCurrent && index === 0 ? '已清空' : '已替换',
  }))
}

function groupHistory(items: MemoryItem[]): Record<SlotName, HistoryRow[]> {
  const grouped: Record<SlotName, MemoryItem[]> = { who: [], where: [], task: [] }
  for (const item of items) {
    const slot = item.slot === 'where' || item.slot === 'task' ? item.slot : 'who'
    grouped[slot].push(item)
  }
  return { who: markSlot(grouped.who), where: markSlot(grouped.where), task: markSlot(grouped.task) }
}

export function CorePage() {
  const { params, setQuery } = useRoute()
  const { token } = useSession()
  const queryKey = params.toString()
  const project = params.get('project') ?? ''
  const focus = params.get('slot')
  const commitProject = useCallback(
    (value: string) => setQuery({ project: value.trim() || null }),
    [setQuery],
  )
  const [projectDraft, setProjectDraft, flushProject] = useDraftParam(project, commitProject)
  const [data, setData] = useState<CoreView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [confirming, setConfirming] = useState<ConfirmState | null>(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadCore(project.trim(), token, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return
        setData(next)
        setError(null)
        setLoading(false)
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setData(null)
        setError(errorText(reason))
        setLoading(false)
      })
    return () => controller.abort()
  }, [project, token, queryKey, reloadKey])

  useEffect(() => {
    if (!focus) return
    document.getElementById(`slot-${focus}`)?.scrollIntoView({ block: 'start' })
  }, [focus])

  const dirty = projectDraft.trim() !== project
  const scopeName = data?.scope || (project ? 'project' : 'global')
  const scopeLabel = data?.project || project || 'global'
  const history = groupHistory(data?.history ?? [])

  async function runConfirm() {
    if (!confirming) return
    setBusy(true)
    try {
      const payload = await confirming.run()
      setNotice(summarizeWrite(payload))
      setConfirming(null)
      setReloadKey((value) => value + 1)
    } catch (reason) {
      if (!isAbort(reason)) setError(errorText(reason))
      setConfirming(null)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="page">
      <section className="fields">
        <label className="project-label">
          项目
          <ProjectField
            value={projectDraft}
            placeholder="留空表示 global"
            onChange={setProjectDraft}
            onSelect={commitProject}
            onFlush={flushProject}
          />
        </label>
        <Button variant="primary" className="refresh" disabled={loading} onClick={() => setReloadKey((value) => value + 1)}>
          {loading ? '读取中' : '刷新'}
        </Button>
      </section>
      {dirty ? <p className="help">项目还没应用，写操作先等这一下。</p> : null}
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      {loading && !data ? <p className="empty">正在读取…</p> : null}
      <section className="core-grid">
        {SLOTS.map((slot) => (
          <SlotCard
            key={`${project}:${slot}`}
            slot={slot}
            item={data?.slots?.[slot] ?? null}
            limit={data?.limits?.[slot]}
            history={history[slot]}
            focused={focus === slot}
            disabled={dirty || loading || busy}
            scopeLabel={scopeName === 'global' ? 'global' : scopeLabel}
            project={project.trim()}
            onAsk={setConfirming}
          />
        ))}
      </section>
      {confirming ? (
        <ConfirmDialog
          title={confirming.title}
          body={confirming.body}
          confirmLabel={confirming.confirmLabel}
          danger={confirming.danger}
          busy={busy}
          onCancel={() => setConfirming(null)}
          onConfirm={() => void runConfirm()}
        />
      ) : null}
    </div>
  )
}

function SlotCard({
  slot,
  item,
  limit,
  history,
  focused,
  disabled,
  scopeLabel,
  project,
  onAsk,
}: {
  slot: SlotName
  item: MemoryItem | null
  limit: number | undefined
  history: HistoryRow[]
  focused: boolean
  disabled: boolean
  scopeLabel: string
  project: string
  onAsk: (next: ConfirmState) => void
}) {
  const { token } = useSession()
  const current = item?.memory ?? ''
  const [text, setText] = useState(current)
  const [source, setSource] = useState(current)
  const [open, setOpen] = useState(false)
  const [detail, setDetail] = useState<HistoryRow | null>(null)
  if (source !== current) {
    setSource(current)
    setText(current)
  }
  const length = codePointLength(text.trim())
  const over = typeof limit === 'number' && length > limit
  const label = SLOT_LABELS[slot]

  function payloadFor(content: string): Record<string, unknown> {
    const body: Record<string, unknown> = { text: content, slot }
    if (project) body.project = project
    const category = item?.category
    if (typeof category === 'string' && CORE_CATEGORIES.some((name) => name === category)) {
      body.category = category
    }
    return body
  }

  function save() {
    const content = text.trim()
    if (!content && !current) return
    if (over) return
    if (!content) {
      onAsk({
        title: `清空 ${label}`,
        confirmLabel: '清空',
        danger: true,
        body: `范围 ${scopeLabel}，块 ${label}。\n只清空这一块。旧文本留在历史里，可以恢复。`,
        run: () => postTool('memory_core_set', payloadFor(''), token),
      })
      return
    }
    onAsk({
      title: `设置 ${label}`,
      confirmLabel: '保存',
      body: `范围 ${scopeLabel}，块 ${label}。\n会替换这一块的当前文本。旧文本留在历史里，可以恢复。其他块不动。`,
      run: () => postTool('memory_core_set', payloadFor(content), token),
    })
  }

  return (
    <article id={`slot-${slot}`} className={focused ? 'card on' : 'card'}>
      <h2>{label}</h2>
      {typeof limit === 'number' ? (
        <p className="help">
          上限 {limit} 字
          {open ? ` · 当前 ${length}` : current ? ` · 已用 ${codePointLength(current)}` : ''}
        </p>
      ) : (
        <p className="help">上限以后端返回的 limits 为准。</p>
      )}
      {current ? <p className="pre">{current}</p> : <p>未设置</p>}
      <div className="row-actions">
        {current ? <CopyButton text={current} label="复制" /> : null}
        <Button onClick={() => setOpen((value) => !value)}>{open ? '收起' : '设置'}</Button>
        {current ? (
          <Button
            disabled={disabled}
            onClick={() =>
              onAsk({
                title: `清空 ${label}`,
                confirmLabel: '清空',
                danger: true,
                body: `范围 ${scopeLabel}，块 ${label}。\n只清空这一块。旧文本留在历史里，可以恢复。`,
                run: () => postTool('memory_core_set', payloadFor(''), token),
              })
            }
          >
            清空
          </Button>
        ) : null}
      </div>
      {open ? (
        <form
          className="stack"
          onSubmit={(event) => {
            event.preventDefault()
            save()
          }}
        >
          <textarea value={text} onChange={(event) => setText(event.target.value)} />
          {over ? <p className="help">超过这一块的上限，还不能提交。</p> : null}
          <Button variant="primary" type="submit" disabled={disabled || over}>
            检查并确认
          </Button>
        </form>
      ) : null}
      <h3>历史</h3>
      {history.length === 0 ? <p className="help">这一块还没有历史。</p> : null}
      <ul className="versions">
        {history.map((row) => (
          <li key={row.item.id} className={row.mark === '当前' ? 'current' : ''}>
            <button
              type="button"
              className="version"
              onClick={() => setDetail(row)}
            >
              <span className="version-head">
                <span className={`tag ${row.mark === '当前' ? 'good' : row.mark === '已清空' ? 'bad' : ''}`}>
                  {row.mark}
                </span>
                <span className="version-time">
                  {formatStamp(row.item.updated_at || row.item.created_at)}
                </span>
              </span>
              <span className="version-text">
                <HoverText text={row.item.memory}>
                  {row.item.memory ? truncateText(row.item.memory, 20) : '—'}
                </HoverText>
              </span>
            </button>
          </li>
        ))}
      </ul>
      {detail ? (
        <VersionDialog
          title={`${label} · 历史版本`}
          mark={detail.mark}
          text={detail.item.memory ?? ''}
          id={detail.item.id}
          createdAt={detail.item.created_at}
          updatedAt={detail.item.updated_at}
          canRestore={detail.mark !== '当前'}
          busy={disabled}
          onRestore={() => {
            const row = detail
            setDetail(null)
            onAsk({
              title: `恢复 ${label}`,
              confirmLabel: '恢复',
              body: `范围 ${scopeLabel}，块 ${label}，历史 id ${row.item.id}。\n只替换这一块里当前有效的那条。其他块不动。`,
              run: () =>
                postTool(
                  'memory_core_restore',
                  { memory_id: row.item.id, ...(project ? { project } : {}) },
                  token,
                ),
            })
          }}
          onClose={() => setDetail(null)}
        />
      ) : null}
    </article>
  )
}
