import { Fragment, useEffect, useRef, useState } from 'react'
import { errorText, getMemory, isAbort, postTool } from '../api.ts'
import {
  CATEGORIES,
  CATEGORY_LABELS,
  TEXT_MAX,
  type SlotName,
} from '../constants.ts'
import {
  codePointLength,
  formatStamp,
  kindLabel,
  memoryTags,
  scopeText,
  summarizeWrite,
  truncateText,
} from '../format.ts'
import { toHash } from '../route.tsx'
import { useSession } from '../session.tsx'
import type { MemoryDetail, MemoryItem } from '../types.ts'
import { Banner, FlashBanner } from './Banner.tsx'
import { ConfirmDialog } from './ConfirmDialog.tsx'
import { CopyButton } from './CopyButton.tsx'
import { HoverText } from './HoverText.tsx'
import { CloseButton } from './ui/CloseButton.tsx'
import { Select } from './ui/Select.tsx'
import { Tag } from './ui/Tag.tsx'

type ConfirmState = {
  title: string
  body: string
  confirmLabel: string
  danger?: boolean
  run: () => Promise<Record<string, unknown>>
  closeAfter?: boolean
}

function memoryIdOk(value: string): boolean {
  return Boolean(value) && value.length <= 200 && !/[\s/\\]/.test(value)
}

function coreHref(item: MemoryItem): string {
  const params = new URLSearchParams()
  if (item.project) params.set('project', item.project)
  const slot: SlotName = item.slot === 'where' || item.slot === 'task' ? item.slot : 'who'
  params.set('slot', slot)
  params.set('tab', 'core')
  return toHash('memories', params)
}

export function MemoryPanel({
  id,
  presentation,
  onClose,
  onOpenId,
  onChanged,
  query,
}: {
  id: string | null
  presentation: 'drawer' | 'inline' | 'modal'
  onClose: () => void
  onOpenId: (id: string) => void
  onChanged: (notice: string) => void
  query?: string
}) {
  const { token } = useSession()
  const [detail, setDetail] = useState<MemoryDetail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [reloadKey, setReloadKey] = useState(0)
  const closeRef = useRef<HTMLButtonElement>(null)
  const previousId = useRef<string | null>(null)
  const close = useRef(onClose)

  useEffect(() => {
    close.current = onClose
  }, [onClose])

  useEffect(() => {
    const openedBefore = previousId.current
    previousId.current = id
    if (presentation !== 'inline' && id && !openedBefore) closeRef.current?.focus()
  }, [id, presentation])

  useEffect(() => {
    if (presentation === 'inline' || !id) return
    const previous = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    function onKey(event: KeyboardEvent) {
      if (event.key !== 'Escape') return
      close.current()
    }
    document.addEventListener('keydown', onKey)
    return () => {
      document.body.style.overflow = previous
      document.removeEventListener('keydown', onKey)
    }
  }, [presentation, id])

  useEffect(() => {
    if (!id) {
      setDetail(null)
      setError(null)
      setLoading(false)
      return
    }
    if (!memoryIdOk(id)) {
      setDetail(null)
      setError('id 里不能有空格或斜杠，这次没有发请求。')
      setLoading(false)
      return
    }
    const controller = new AbortController()
    setLoading(true)
    setError(null)
    getMemory(id, token, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return
        setDetail(next)
        setLoading(false)
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setDetail(null)
        setError(errorText(reason))
        setLoading(false)
      })
    return () => controller.abort()
  }, [id, token, reloadKey])

  if (!id) return null

  const item = detail?.memory ? { ...detail.memory, active: detail.active } : null
  const scrollToVersions = () =>
    document
      .getElementById('memory-versions')
      ?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  const content = (
    <>
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      {loading && !item ? <p className="empty">正在读取…</p> : null}
      {item ? (
        <DetailBody
          item={item}
          detail={detail}
          query={query}
          onOpenId={onOpenId}
          onDone={(message, closeAfter) => {
            setNotice(message)
            onChanged(message)
            if (closeAfter) onClose()
            else setReloadKey((value) => value + 1)
          }}
        />
      ) : null}
    </>
  )

  if (presentation === 'inline') {
    return (
      <section className="panel-inline">
        <div className="panel">
          <div className="drawer-top">
            <h2 id="memory-title">记忆详情</h2>
            <div className="row-actions">
              {item ? (
                <button type="button" className="ghost" onClick={scrollToVersions}>
                  版本链
                </button>
              ) : null}
              <button ref={closeRef} type="button" className="ghost" onClick={onClose}>
                收起
              </button>
            </div>
          </div>
          {content}
        </div>
      </section>
    )
  }

  if (presentation === 'modal') {
    return (
      <div className="dialog-backdrop memory-detail-backdrop">
        <section
          className="memory-detail-dialog"
          role="dialog"
          aria-modal="true"
          aria-labelledby="memory-title"
        >
          <header className="memory-detail-head">
            <div className="memory-detail-head-title">
              <h2 id="memory-title">记忆详情</h2>
              {item ? (
                <span className="memory-detail-summary">
                  {scopeText(item)}
                  {item.category ? ' · ' + item.category : ''}
                </span>
              ) : null}
            </div>
            <div className="memory-detail-head-actions">
              {item ? (
                <button type="button" className="ghost memory-detail-jump" onClick={scrollToVersions}>
                  版本链
                </button>
              ) : null}
              <CloseButton ref={closeRef} onClick={onClose} label="关闭记忆详情" />
            </div>
          </header>
          <div className="memory-detail-content">{content}</div>
        </section>
      </div>
    )
  }

  return (
    <div className="backdrop">
      <div className="drawer" role="dialog" aria-modal="true" aria-labelledby="memory-title">
        <div className="panel">
          <div className="drawer-top">
            <h2 id="memory-title">记忆详情</h2>
            <div className="row-actions">
              {item ? (
                <button type="button" className="ghost" onClick={scrollToVersions}>
                  版本链
                </button>
              ) : null}
              <button ref={closeRef} type="button" className="ghost" onClick={onClose}>
                关闭
              </button>
            </div>
          </div>
          {content}
        </div>
      </div>
    </div>
  )
}

function DetailBody({
  item,
  detail,
  query,
  onOpenId,
  onDone,
}: {
  item: MemoryItem
  detail: MemoryDetail | null
  query?: string
  onOpenId: (id: string) => void
  onDone: (message: string, closeAfter: boolean) => void
}) {
  const versions = detail?.versions ?? []
  const provenance = [
    ['writer', item.provenance_writer],
    ['method', item.provenance_method],
    ['confidence', item.provenance_confidence],
    ['ref', item.provenance_ref],
    ['scope', item.provenance_scope],
  ].filter((entry) => entry[1] !== undefined && entry[1] !== null && entry[1] !== '')
  const kind = kindLabel(item.kind)

  return (
    <div className="memory-detail-layout">
      <div className="memory-detail-column">
        <div className="memory-detail-lead">
          <div className="tags">
            {memoryTags(item).map((tag) => (
              <span key={tag.key} className={'tag ' + tag.tone}>
                {tag.label}
              </span>
            ))}
          </div>
          <div className="memory-detail-body-head">
            <span className="memory-detail-label">正文</span>
            <CopyButton text={item.memory ?? ''} label="复制正文" />
          </div>
          <p className="pre memory-body">{item.memory || '—'}</p>
        </div>

        <section className="memory-detail-section">
          <h3>基础</h3>
          <dl className="meta">
            <dt>id</dt>
            <dd className="mono">
              {item.id} <CopyButton text={item.id} />
            </dd>
            <dt>类别</dt>
            <dd>{item.category ? <Tag tone="primary">{item.category}</Tag> : '—'}</dd>
            <dt>来源</dt>
            <dd>{item.source || '—'}</dd>
            {kind ? (
              <>
                <dt>kind</dt>
                <dd>
                  <Tag>{kind}</Tag>
                </dd>
              </>
            ) : null}
            {item.episode_id ? (
              <>
                <dt>episode_id</dt>
                <dd className="mono">{item.episode_id}</dd>
              </>
            ) : null}
            <dt>scope</dt>
            <dd>{item.scope ? <Tag>{item.scope}</Tag> : '—'}</dd>
            <dt>project</dt>
            <dd>
              {item.project ? <Tag className="tag--truncate">{item.project}</Tag> : '—'}
            </dd>
            <dt>创建</dt>
            <dd>{formatStamp(item.created_at)}</dd>
            <dt>更新</dt>
            <dd>{formatStamp(item.updated_at)}</dd>
          </dl>
        </section>

        <section className="memory-detail-section memory-detail-versions">
          <h3 id="memory-versions">版本链</h3>
          {(detail?.version_prev || detail?.version_next) && (
            <p className="row-actions">
              {detail.version_prev ? (
                <button type="button" className="ghost" onClick={() => onOpenId(detail.version_prev!)}>
                  上一版
                </button>
              ) : null}
              {detail.version_next ? (
                <button type="button" className="ghost" onClick={() => onOpenId(detail.version_next!)}>
                  下一版
                </button>
              ) : null}
            </p>
          )}
          {versions.length === 0 ? (
            <p className="empty">没有版本链。</p>
          ) : (
            <ol className="versions">
              {versions.map((version) => {
                const current = version.id === item.id
                const inactive = version.active === false && !current
                return (
                  <li key={version.id} className={current ? 'current' : inactive ? 'inactive' : ''}>
                    <button
                      type="button"
                      className="version"
                      onClick={() => onOpenId(version.id)}
                      disabled={current}
                    >
                      <span className="tags">
                        {current ? <span className="tag">正在查看</span> : null}
                        {version.id === detail?.active_id ? <span className="tag good">当前有效</span> : null}
                        {version.active === false ? <span className="tag bad">失效</span> : null}
                      </span>
                      <HoverText className="clip" text={version.memory}>
                        {version.memory ? truncateText(version.memory, 20) : '—'}
                      </HoverText>
                    </button>
                  </li>
                )
              })}
            </ol>
          )}
        </section>
      </div>

      <div className="memory-detail-column">
        <section className="memory-detail-section">
          <h3>状态</h3>
          <dl className="meta">
            <dt>active</dt>
            <dd>{item.active === false ? '否' : '是'}</dd>
            {item.storage_tier ? (
              <>
                <dt>storage_tier</dt>
                <dd>{item.storage_tier}</dd>
              </>
            ) : null}
            {item.expiration_date ? (
              <>
                <dt>expiration_date</dt>
                <dd>{item.expiration_date}</dd>
              </>
            ) : null}
            {item.sensitivity ? (
              <>
                <dt>sensitivity</dt>
                <dd>{item.sensitivity}</dd>
              </>
            ) : null}
          </dl>
        </section>

        <section className="memory-detail-section">
          <h3>时间</h3>
          <dl className="meta">
            <dt>valid_from</dt>
            <dd>{formatStamp(item.valid_from)}</dd>
            <dt>valid_to</dt>
            <dd>{formatStamp(item.valid_to)}</dd>
            <dt>invalid_at</dt>
            <dd>{formatStamp(item.invalid_at)}</dd>
          </dl>
        </section>

        <section className="memory-detail-section">
          <h3>使用</h3>
          <dl className="meta">
            <dt>access_count</dt>
            <dd>{item.access_count ?? '—'}</dd>
            <dt>last_accessed_at</dt>
            <dd>{formatStamp(item.last_accessed_at)}</dd>
            <dt>cite_count</dt>
            <dd>{item.cite_count ?? '—'}</dd>
            <dt>reject_count</dt>
            <dd>{item.reject_count ?? '—'}</dd>
          </dl>
        </section>

        {provenance.length > 0 ? (
          <section className="memory-detail-section">
            <h3>provenance</h3>
            <dl className="meta">
              {provenance.map(([label, value]) => (
                <Fragment key={String(label)}>
                  <dt>{label}</dt>
                  <dd>{String(value)}</dd>
                </Fragment>
              ))}
            </dl>
          </section>
        ) : null}

        <WriteActions item={item} query={query} onDone={onDone} />
      </div>
    </div>
  )
}

function WriteActions({
  item,
  query,
  onDone,
}: {
  item: MemoryItem
  query?: string
  onDone: (message: string, closeAfter: boolean) => void
}) {
  const { token } = useSession()
  const [mode, setMode] = useState<'edit' | 'supersede' | null>(null)
  const [confirming, setConfirming] = useState<ConfirmState | null>(null)
  const [busy, setBusy] = useState(false)
  const [formError, setFormError] = useState<string | null>(null)
  const scope = scopeText(item)
  const slot: SlotName = item.slot === 'where' || item.slot === 'task' ? item.slot : 'who'

  function ask(next: ConfirmState) {
    setFormError(null)
    setConfirming(next)
  }

  async function runConfirm() {
    if (!confirming) return
    setBusy(true)
    try {
      const payload = await confirming.run()
      const message = summarizeWrite(payload)
      setConfirming(null)
      setMode(null)
      onDone(message, confirming.closeAfter === true)
    } catch (error) {
      if (!isAbort(error)) setFormError(errorText(error))
      setConfirming(null)
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="writes">
      <h3>写入</h3>
      {formError ? <Banner tone="bad" text={formError} /> : null}
      <div className="row-actions">
        <button type="button" className="ghost" onClick={() => setMode(mode === 'edit' ? null : 'edit')}>
          编辑
        </button>
        {item.core ? (
          <a className="ghost link-button" href={coreHref(item)}>
            到核心记忆替换 {slot}
          </a>
        ) : (
          <button
            type="button"
            className="ghost"
            onClick={() => setMode(mode === 'supersede' ? null : 'supersede')}
          >
            用新记忆取代
          </button>
        )}
        <button
          type="button"
          className="ghost"
          onClick={() =>
            ask({
              title: '删除这条记忆',
              danger: true,
              confirmLabel: '删除',
              closeAfter: true,
              body: `范围 ${scope}，id ${item.id}。\n这会删除这条记忆，不能从这里退回。`,
              run: () => postTool('memory_delete', { memory_id: item.id }, token),
            })
          }
        >
          删除
        </button>
        <button
          type="button"
          className="ghost"
          onClick={() =>
            ask({
              title: '记为有用',
              confirmLabel: '确认',
              body: `范围 ${scope}，id ${item.id}。\n记录还在，只影响以后的排序。`,
              run: () =>
                postTool(
                  'memory_feedback',
                  { memory_id: item.id, verdict: 'useful', ...(item.project ? { project: item.project } : {}) },
                  token,
                ),
            })
          }
        >
          有用
        </button>
        <button
          type="button"
          className="ghost"
          onClick={() =>
            ask({
              title: '记为不对',
              confirmLabel: '确认',
              body: `范围 ${scope}，id ${item.id}。\n记录还在，只影响以后的排序。\n标记为 wrong 不会隐藏这条记忆。${
                query?.trim() ? '\n这次检索的问句会另存成回归题，不改冻结题面。' : ''
              }`,
              run: () =>
                postTool(
                  'memory_feedback',
                  {
                    memory_id: item.id,
                    verdict: 'wrong',
                    ...(item.project ? { project: item.project } : {}),
                    ...(query?.trim() ? { query: query.trim() } : {}),
                  },
                  token,
                ),
            })
          }
        >
          不对
        </button>
      </div>
      {mode === 'edit' ? (
        <EditForm
          key={`${item.id}:${item.updated_at ?? ''}`}
          item={item}
          onAsk={ask}
          onError={setFormError}
        />
      ) : null}
      {mode === 'supersede' && !item.core ? (
        <SupersedeForm item={item} onAsk={ask} onError={setFormError} />
      ) : null}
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
    </section>
  )
}

function EditForm({
  item,
  onAsk,
  onError,
}: {
  item: MemoryItem
  onAsk: (next: ConfirmState) => void
  onError: (message: string | null) => void
}) {
  const { token } = useSession()
  const [text, setText] = useState(item.memory ?? '')
  const [category, setCategory] = useState(item.category ?? '')
  const [expiration, setExpiration] = useState(item.expiration_date ?? '')
  const [clearExpiration, setClearExpiration] = useState(false)
  const length = codePointLength(text.trim())

  function submit() {
    const payload: Record<string, unknown> = { memory_id: item.id }
    const nextText = text.trim()
    if (nextText && nextText !== (item.memory ?? '').trim()) payload.text = nextText
    if (category && category !== (item.category ?? '')) payload.category = category
    if (clearExpiration) payload.clear_expiration = true
    else if (expiration && expiration !== (item.expiration_date ?? '')) payload.expiration_date = expiration
    if (Object.keys(payload).length === 1) {
      onError('没有要提交的修改。留空的正文表示不改它。')
      return
    }
    if (typeof payload.text === 'string' && codePointLength(payload.text) > TEXT_MAX) {
      onError(`正文超过 ${TEXT_MAX} 字，没有发请求。`)
      return
    }
    onError(null)
    onAsk({
      title: '修改这条记忆',
      confirmLabel: '保存',
      body: `范围 ${scopeText(item)}，id ${item.id}。\n只改正文、类别或到期日。不能改敏感级别，也不能改 valid_from。\n这次是原地修改，不会生成新版本，不能从版本链退回。`,
      run: () => postTool('memory_update', payload, token),
    })
  }

  return (
    <form
      className="stack"
      onSubmit={(event) => {
        event.preventDefault()
        submit()
      }}
    >
      <label>
        正文
        <textarea value={text} onChange={(event) => setText(event.target.value)} />
      </label>
      <p className="help">
        {length} / {TEXT_MAX} 字
      </p>
      <label>
        类别
        <Select
          value={category}
          ariaLabel="类别"
          onChange={setCategory}
          options={[
            { value: '', label: '不修改' },
            ...CATEGORIES.map((name) => ({ value: name, label: CATEGORY_LABELS[name] })),
          ]}
        />
      </label>
      <label>
        到期日
        <input
          type="date"
          value={clearExpiration ? '' : expiration}
          disabled={clearExpiration}
          onChange={(event) => setExpiration(event.target.value)}
        />
      </label>
      <label className="check">
        <input
          type="checkbox"
          checked={clearExpiration}
          onChange={(event) => setClearExpiration(event.target.checked)}
        />
        清除到期日
      </label>
      <button type="submit" className="primary">
        检查并确认
      </button>
    </form>
  )
}

function SupersedeForm({
  item,
  onAsk,
  onError,
}: {
  item: MemoryItem
  onAsk: (next: ConfirmState) => void
  onError: (message: string | null) => void
}) {
  const { token } = useSession()
  const [text, setText] = useState('')
  const [category, setCategory] = useState(item.category && item.category !== 'summary' ? item.category : 'fact')
  const [validFrom, setValidFrom] = useState('')
  const [expiration, setExpiration] = useState('')
  const [sensitivity, setSensitivity] = useState<'normal' | 'private'>('normal')
  const length = codePointLength(text.trim())
  const project = item.project || ''

  function submit() {
    const content = text.trim()
    if (!content) {
      onError('取代需要一段新正文。')
      return
    }
    if (codePointLength(content) > TEXT_MAX) {
      onError(`正文超过 ${TEXT_MAX} 字，没有发请求。`)
      return
    }
    if (sensitivity === 'private' && !project) {
      onError('私密记忆必须属于某个 project。当前这条没有 project，不能标成私密。')
      return
    }
    onError(null)
    const payload: Record<string, unknown> = {
      text: content,
      category,
      supersedes: item.id,
      sensitivity,
      split: false,
    }
    if (project) payload.project = project
    if (validFrom) payload.valid_from = validFrom
    if (expiration) payload.expiration_date = expiration
    const privateNote =
      sensitivity === 'private' && !expiration ? '\n未填到期日，私密记忆默认 90 个 UTC 日之后到期。' : ''
    onAsk({
      title: '用新记忆取代当前条',
      confirmLabel: '写入',
      body: `范围 ${scopeText(item)}，id ${item.id}。\n会新增一条记忆并取代当前条。旧条留在版本链里，可以再打开。这次不会直接删掉它。${privateNote}`,
      run: () => postTool('memory_add', payload, token),
    })
  }

  return (
    <form
      className="stack"
      onSubmit={(event) => {
        event.preventDefault()
        submit()
      }}
    >
      <label>
        新正文
        <textarea value={text} onChange={(event) => setText(event.target.value)} />
      </label>
      <p className="help">
        {length} / {TEXT_MAX} 字
      </p>
      <label>
        类别
        <Select
          value={category}
          ariaLabel="类别"
          onChange={setCategory}
          options={CATEGORIES.filter((name) => name !== 'summary').map((name) => ({
            value: name,
            label: CATEGORY_LABELS[name],
          }))}
        />
      </label>
      <label>
        valid_from
        <input type="date" value={validFrom} onChange={(event) => setValidFrom(event.target.value)} />
      </label>
      <label>
        到期日
        <input type="date" value={expiration} onChange={(event) => setExpiration(event.target.value)} />
      </label>
      <label>
        敏感级别
        <Select
          value={sensitivity}
          ariaLabel="敏感级别"
          onChange={(next) => setSensitivity(next === 'private' ? 'private' : 'normal')}
          options={[
            { value: 'normal', label: 'normal' },
            { value: 'private', label: 'private' },
          ]}
        />
      </label>
      <p className="help">project：{project || 'global'}</p>
      <button type="submit" className="primary">
        检查并确认
      </button>
    </form>
  )
}