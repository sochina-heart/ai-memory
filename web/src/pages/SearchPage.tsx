import { useCallback, useEffect, useState } from 'react'
import { errorText, isAbort, searchDashboard } from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { MemoryPanel } from '../components/MemoryPanel.tsx'
import { MemoryTable } from '../components/MemoryTable.tsx'
import { PageSizeSelect, Pager } from '../components/Pager.tsx'
import { ProjectField } from '../components/ProjectField.tsx'
import { ScopeSelect } from '../components/ScopeSelect.tsx'
import { Button } from '../components/ui/Button.tsx'
import { ClearableInput } from '../components/ui/ClearableInput.tsx'
import { Select } from '../components/ui/Select.tsx'
import {
  CATEGORIES,
  CATEGORY_LABELS,
  MODE_LABELS,
  MODES,
  NOTE_LABELS,
  PAGE_SIZES,
  PAGE_SIZE_DEFAULT,
  QUERY_MAX,
  SCOPE_ONLY,
  SLOT_LABELS,
  SLOTS,
  TRIAL_KNOBS,
} from '../constants.ts'
import { useDraftParam } from '../draft.ts'
import { codePointLength, isDay, isMemoryCold, isMemoryPrivate } from '../format.ts'
import { readEnum, readFlag, useRoute } from '../route.tsx'
import { useSession } from '../session.tsx'
import type { MemoryItem, SearchExplain, SearchResponse } from '../types.ts'

type PageView = 'search' | 'brief' | 'trial'

function pageView(params: URLSearchParams): PageView {
  const raw = params.get('view')
  if (raw === 'brief' || raw === 'trial') return raw
  return 'search'
}

function parseKnob(text: string, knob: (typeof TRIAL_KNOBS)[number]): { value?: number; error?: string } {
  const raw = text.trim()
  if (!raw) return {}
  const pattern = knob.integer ? /^\d+$/ : /^\d+(\.\d+)?$/
  if (!pattern.test(raw)) {
    return {
      error: knob.integer
        ? `${knob.label} 需要是 ${knob.low} 到 ${knob.high} 的整数`
        : `${knob.label} 需要是 ${knob.low} 到 ${knob.high} 的数`,
    }
  }
  const value = Number(raw)
  if (value < knob.low || value > knob.high) {
    return { error: `${knob.label} 需要在 ${knob.low} 到 ${knob.high} 之间` }
  }
  return { value }
}

function parsedKnobs(params: URLSearchParams): { body: Record<string, number>; error: string | null } {
  const body: Record<string, number> = {}
  for (const knob of TRIAL_KNOBS) {
    const parsed = parseKnob(params.get(knob.key) ?? '', knob)
    if (parsed.error) return { body: {}, error: parsed.error }
    if (parsed.value !== undefined) body[knob.key] = parsed.value
  }
  return { body, error: null }
}

function limitIn(params: URLSearchParams): number {
  const raw = params.get('limit')
  if (!raw || !/^\d+$/.test(raw)) return PAGE_SIZE_DEFAULT
  const value = Number(raw)
  return PAGE_SIZES.some((item) => item === value) ? value : PAGE_SIZE_DEFAULT
}

export function SearchPage() {
  const { params, setQuery } = useRoute()
  const { token } = useSession()
  const queryKey = params.toString()
  const urlQuery = params.get('query') ?? ''
  const project = params.get('project') ?? ''
  const includeGlobal = readFlag(params, 'include_global', true)
  const includeCold = readFlag(params, 'include_cold', false)
  const includePrivate = readFlag(params, 'include_private', false)
  const onlyRaw = params.get('only')
  const only: (typeof SCOPE_ONLY)[number] | '' = SCOPE_ONLY.some((item) => item === onlyRaw)
    ? (onlyRaw as (typeof SCOPE_ONLY)[number])
    : ''
  const commitQuery = useCallback((value: string) => {
    if (codePointLength(value.trim()) > QUERY_MAX) return
    setQuery({ query: value.trim() || null, offset: null })
  }, [setQuery])
  const commitProject = useCallback(
    (value: string) => {
      const trimmed = value.trim()
      const plainScope = !includeCold && !includePrivate && !only
      setQuery({
        project: trimmed || null,
        offset: null,
        ...(trimmed && includeGlobal && plainScope ? { include_global: '0' } : {}),
        ...(!trimmed && !includeGlobal && plainScope ? { include_global: null } : {}),
      })
    },
    [setQuery, includeGlobal, includeCold, includePrivate, only],
  )
  const [queryDraft, setQueryDraft, flushQuery] = useDraftParam(urlQuery, commitQuery)
  const [projectDraft, setProjectDraft, flushProject] = useDraftParam(project, commitProject)
  const [data, setData] = useState<SearchResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [blocked, setBlocked] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [reloadKey, setReloadKey] = useState(0)
  // 无查询时直接展示简报高分记忆。
  const [defaultSearch, setDefaultSearch] = useState<SearchResponse | null>(null)
  const [defaultKind, setDefaultKind] = useState<'brief' | null>(null)
  const [defaultLoading, setDefaultLoading] = useState(false)
  const [defaultError, setDefaultError] = useState<string | null>(null)

  const view = pageView(params)
  const knobParse = view === 'trial' ? parsedKnobs(params) : { body: {}, error: null }
  const trialKey = view === 'trial' && !knobParse.error ? JSON.stringify(knobParse.body) : ''
  const category = params.get('category') ?? ''
  const asOf = params.get('as_of') ?? ''
  const mode = readEnum(params, 'mode', MODES, 'hybrid')
  const limit = limitIn(params)
  const offsetRaw = Number(params.get('offset'))
  const offset = Number.isInteger(offsetRaw) && offsetRaw >= 0 ? offsetRaw : 0
  const tooLong = codePointLength(queryDraft.trim()) > QUERY_MAX
  const categoryInvalid = Boolean(category) && !CATEGORIES.some((item) => item === category)
  const asOfInvalid = Boolean(asOf) && !isDay(asOf)
  const scopeBlocked = !includeGlobal && !project.trim()
  const waitingQuery = (view === 'search' || view === 'trial') && !urlQuery.trim()
  // 没有查询时直接拉简报高分记忆。试调必须有查询，才能解释命中或拒答。
  const fallback = view === 'search' && waitingQuery

  useEffect(() => {
    if (scopeBlocked) {
      setBlocked('范围选了「仅当前项目」但没填 project。请填写 project 后再查询。这次没有发请求。')
      setData(null)
      setError(null)
      setLoading(false)
      return
    }
    if (categoryInvalid || asOfInvalid) {
      setBlocked(null)
      setData(null)
      setError(categoryInvalid ? '类别不在可选范围内，这次没有发请求。' : '回看日期需要是 YYYY-MM-DD，这次没有发请求。')
      setLoading(false)
      return
    }
    if (knobParse.error) {
      setBlocked(`${knobParse.error}。这次没有发请求。`)
      setData(null)
      setError(null)
      setLoading(false)
      return
    }
    if ((view === 'search' || view === 'trial') && (waitingQuery || tooLong)) {
      setBlocked(null)
      setError(null)
      setLoading(false)
      if (waitingQuery) setData(null)
      return
    }
    const controller = new AbortController()
    setLoading(true)
    setBlocked(null)
    const body: Record<string, unknown> =
      view === 'brief'
        ? {
            view: 'brief',
            limit,
            offset,
            include_global: includeGlobal,
            ...(project.trim() ? { project: project.trim() } : {}),
            ...(asOf ? { as_of: asOf } : {}),
          }
        : {
            view: 'search',
            query: urlQuery.trim(),
            limit,
            mode,
            include_global: includeGlobal,
            include_cold: includeCold,
            include_private: includePrivate,
            ...(project.trim() ? { project: project.trim() } : {}),
            ...(category ? { category } : {}),
            ...(asOf ? { as_of: asOf } : {}),
            ...(view === 'trial' ? { explain: true, ...knobParse.body } : {}),
          }
    searchDashboard(body, token, controller.signal)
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
  }, [
    scopeBlocked,
    categoryInvalid,
    asOfInvalid,
    view,
    waitingQuery,
    tooLong,
    urlQuery,
    project,
    includeGlobal,
    includeCold,
    includePrivate,
    category,
    asOf,
    mode,
    view === 'trial' ? trialKey : '',
    knobParse.error,
    limit,
    offset,
    token,
    queryKey,
    reloadKey,
  ])

  useEffect(() => {
    const clear = () => {
      setDefaultSearch(null)
      setDefaultKind(null)
      setDefaultLoading(false)
      setDefaultError(null)
    }
    if (!fallback) {
      clear()
      return
    }
    if (scopeBlocked || categoryInvalid || asOfInvalid || tooLong) {
      clear()
      return
    }
    const controller = new AbortController()
    setDefaultLoading(true)
    setDefaultError(null)
    const trimmed = project.trim()
    const briefBody: Record<string, unknown> = {
      limit,
      offset,
      include_global: includeGlobal,
      ...(trimmed ? { project: trimmed } : {}),
      ...(asOf ? { as_of: asOf } : {}),
    }
    searchDashboard({ view: 'brief', ...briefBody }, token, controller.signal)
      .then((res) => {
        if (controller.signal.aborted) return
        if (res.ok === false) throw new Error('unavailable')
        setDefaultSearch(res)
        setDefaultKind('brief')
      })
      .catch(() => {
        if (!controller.signal.aborted) setDefaultError('默认记忆接口不可用。')
      })
      .finally(() => {
        if (!controller.signal.aborted) setDefaultLoading(false)
      })
    return () => controller.abort()
  }, [
    fallback,
    scopeBlocked,
    categoryInvalid,
    asOfInvalid,
    tooLong,
    limit,
    offset,
    project,
    includeGlobal,
    asOf,
    token,
    reloadKey,
  ])

  const mainPayload = fallback ? defaultSearch : data
  const results = mainPayload?.results ?? []
  const memories = mainPayload?.memories ?? []
  const related = mainPayload?.related
  const note = mainPayload?.note
  const isMemoryList = fallback || view === 'brief'
  const rows = isMemoryList ? memories : tooLong ? [] : results
  // 「只看冷藏/私密」服务端没有对应参数，只能按当前页数据筛，不影响 total 与翻页。
  // 简报和默认数据不认冷藏/私密开关，这两条路径不筛。
  const onlyActive = view !== 'brief' && !fallback
  const visibleRows =
    onlyActive && only === 'cold'
      ? rows.filter((row) => isMemoryCold(row))
      : onlyActive && only === 'private'
        ? rows.filter((row) => isMemoryPrivate(row))
        : rows
  const loadingNow = fallback ? defaultLoading : loading
  const errorNow = fallback ? defaultError : error
  // 只有服务端给出 total 时才分页：旧服务不返回 total，此时不渲染分页，避免翻页翻不动。
  const pageTotal = fallback
    ? defaultKind
      ? (defaultSearch?.total ?? null)
      : null
    : view === 'brief'
      ? (data?.total ?? null)
      : null
  const page = Math.floor(offset / limit) + 1
  const pages = pageTotal === null ? 1 : Math.max(1, Math.ceil(pageTotal / limit))
  const pageRows = rows.length
  const goPage = (target: number) => {
    const next = Math.max(1, Math.min(pages, target))
    setQuery({ offset: next === 1 ? null : String((next - 1) * limit) })
    // 翻页后回到列表顶部，否则新一页停在上一页的底部。
    requestAnimationFrame(() => {
      document.getElementById('mem-list')?.scrollIntoView({ block: 'start' })
    })
  }
  const pager =
    pageTotal !== null && pageTotal > 0 ? (
      <Pager
        page={page}
        pages={pages}
        total={pageTotal}
        pageSize={limit}
        hasPrev={offset > 0}
        hasNext={offset + pageRows < pageTotal}
        loading={loadingNow}
        onPrev={() => goPage(page - 1)}
        onNext={() => goPage(page + 1)}
        onPage={goPage}
        onPageSize={(size) =>
          setQuery({ limit: size === PAGE_SIZE_DEFAULT ? null : String(size), offset: null })
        }
      />
    ) : null
  const empty = searchEmpty({
    tooLong,
    queryDraft,
    blocked,
    fallback,
    defaultLoading,
    defaultError,
    memoriesLength: memories.length,
    note,
    waitingQuery,
    view,
    loading,
    error,
    rowsLength: rows.length,
    visibleLength: visibleRows.length,
    only,
    includePrivate,
    includeCold,
    category,
    asOf,
    project,
    includeGlobal,
  })

  const relatedBlock =
    related && related.length > 0 ? (
      <section>
        <h2>相关记忆</h2>
        <MemoryTable rows={related} empty="" onOpen={(id) => setQuery({ id })} />
      </section>
    ) : null

  return (
    <div className="page wide">
      <div className="segmented" role="group" aria-label="检索、简报或试调">
        <button type="button" aria-pressed={view === 'search'} onClick={() => setQuery({ view: null, offset: null })}>
          检索
        </button>
        <button type="button" aria-pressed={view === 'brief'} onClick={() => setQuery({ view: 'brief', offset: null })}>
          简报
        </button>
        <button type="button" aria-pressed={view === 'trial'} onClick={() => setQuery({ view: 'trial', offset: null })}>
          试调
        </button>
      </div>
      <section className={view === 'brief' ? 'fields' : 'fields fields-search'}>
        {view !== 'brief' ? (
          <label className="grow">
            查询
            <ClearableInput
              value={queryDraft}
              onChange={setQueryDraft}
              onClear={() => setQueryDraft('')}
              onBlur={() => flushQuery()}
              clearLabel="清除查询"
            />
          </label>
        ) : null}
        <label className="project-label">
          项目
          <ProjectField
            value={projectDraft}
            onChange={setProjectDraft}
            onSelect={commitProject}
            onFlush={flushProject}
          />
        </label>
        {view !== 'brief' ? (
          <label className="field-category">
            类别
            <Select
              value={CATEGORIES.some((item) => item === category) ? category : ''}
              ariaLabel="类别"
              onChange={(next) => setQuery({ category: next || null, offset: null })}
              options={[
                { value: '', label: '全部' },
                ...CATEGORIES.map((name) => ({ value: name, label: CATEGORY_LABELS[name] })),
              ]}
            />
          </label>
        ) : null}
        {view !== 'brief' ? (
          <label className="field-mode">
            模式
            <Select
              value={mode}
              ariaLabel="模式"
              onChange={(next) => setQuery({ mode: next === 'hybrid' ? null : next, offset: null })}
              options={MODES.map((name) => ({ value: name, label: MODE_LABELS[name] }))}
            />
          </label>
        ) : null}
        {pager ? null : (
          <PageSizeSelect
            value={limit}
            label={view === 'brief' ? '每页' : '条数'}
            onChange={(size) =>
              setQuery({ limit: size === PAGE_SIZE_DEFAULT ? null : String(size), offset: null })
            }
          />
        )}
        <label className="field-asof">
          回看日期
          <input
            type="date"
            value={asOfInvalid ? '' : asOf}
            onChange={(event) => setQuery({ as_of: event.target.value || null, offset: null })}
          />
        </label>
        <ScopeSelect
          className="field-scope"
          includeGlobal={includeGlobal}
          includeCold={includeCold}
          includePrivate={includePrivate}
          only={only}
          onChange={setQuery}
          brief={view === 'brief'}
        />
        {project.trim() && includeGlobal && !includeCold && !includePrivate && !only ? (
          <span className="scope-hint">只看项目请选「仅当前项目」</span>
        ) : null}
        <Button variant="primary" className="refresh" disabled={loadingNow} onClick={() => setReloadKey((value) => value + 1)}>
          {loadingNow ? '读取中' : '刷新'}
        </Button>
      </section>
      {view === 'trial' ? <TrialFields setQuery={setQuery} params={params} /> : null}
      {tooLong ? (
        <Banner tone="bad" text={`查询超过 ${QUERY_MAX} 字（当前 ${codePointLength(queryDraft.trim())}）。已拦住，没有发请求。`} />
      ) : null}
      {blocked ? <Banner text={blocked} /> : null}
      {errorNow && !tooLong ? <Banner tone="bad" text={errorNow} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      {data && view === 'trial' && !fallback ? <TrialExplain data={data} onOpen={(id) => setQuery({ id })} /> : null}
      {data && view !== 'brief' && !fallback ? (
        <p className="help">
          命中模式 {data.mode ?? '—'}
          {note ? ` · note ${note}${NOTE_LABELS[note] ? `（${NOTE_LABELS[note]}）` : ''}` : ''}
        </p>
      ) : null}
      {view === 'brief' && data ? <BriefCore items={data.core ?? []} onOpen={(id) => setQuery({ id })} /> : null}
      <MemoryTable
        rows={blocked ? [] : visibleRows}
        empty={empty}
        anchorId="mem-list"
        onOpen={(id) => setQuery({ id })}
      />
      {pager}
      {relatedBlock}
      <MemoryPanel
        id={params.get('id')}
        presentation="drawer"
        query={urlQuery}
        onClose={() => setQuery({ id: null })}
        onOpenId={(next) => setQuery({ id: next })}
        onChanged={(message) => {
          setNotice(message)
          setReloadKey((value) => value + 1)
        }}
      />
    </div>
  )
}

function searchEmpty(input: {
  tooLong: boolean
  queryDraft: string
  blocked: string | null
  fallback: boolean
  defaultLoading: boolean
  defaultError: string | null
  memoriesLength: number
  note: string | undefined
  waitingQuery: boolean
  view: PageView
  loading: boolean
  error: string | null
  rowsLength: number
  visibleLength: number
  only: string
  includePrivate: boolean
  includeCold: boolean
  category: string
  asOf: string
  project: string
  includeGlobal: boolean
}): string {
  if (input.tooLong) {
    return `查询超过 ${QUERY_MAX} 字（当前 ${codePointLength(input.queryDraft.trim())}）。已拦住，没有发请求。`
  }
  if (input.blocked) return input.blocked
  if (input.fallback) {
    if (input.defaultLoading) return '正在准备默认记忆…'
    if (input.defaultError) return '默认记忆接口不可用。输入查询可改为检索。'
    if (input.memoriesLength === 0) return '简报没有返回可列出的记忆。输入查询可改为检索。'
    return ''
  }
  if (input.note === 'no_relevant_match') return '本页最高原始余弦低于弃答门槛，结果已清空。'
  if (input.waitingQuery) return input.view === 'trial' ? '输入查询后开始试调。' : '输入查询后开始检索。'
  if (input.loading) return '正在读取…'
  if (input.error) return '没有可显示的记录。'
  if (input.view === 'brief') return '简报不包含私密记忆。这里没有可列出的其他记忆。'
  if (input.rowsLength > 0 && input.visibleLength === 0) {
    return input.only === 'cold'
      ? '本页没有冷藏记忆。只看冷藏按当前页筛，翻页可能还有。'
      : '本页没有私密记忆。只看私密按当前页筛，翻页可能还有。'
  }
  if (!input.includePrivate || !input.includeCold || Boolean(input.category || input.asOf || input.project || !input.includeGlobal)) {
    return '这次没有命中。私密和冷藏默认不返回，可在「范围」里选「冷藏」「私密」或「全部包含」。'
  }
  return '没有记录。'
}

function formatFactor(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  return String(Math.round(value * 1_000_000) / 1_000_000)
}

function TrialFields({
  params,
  setQuery,
}: {
  params: URLSearchParams
  setQuery: (patch: Record<string, string | null>) => void
}) {
  const commitKnob = useCallback(
    (key: string, next: string) => {
      setQuery({ [key]: next.trim() || null })
    },
    [setQuery],
  )
  return (
    <section className="fields fields-trial">
      <p className="help trial-note">留空用线上配置。填了的数只覆盖这一次检索，不写回配置。</p>
      {TRIAL_KNOBS.map((knob) => (
        <TrialField
          key={knob.key}
          name={knob.key}
          label={knob.label}
          value={params.get(knob.key) ?? ''}
          commitKnob={commitKnob}
        />
      ))}
    </section>
  )
}

function TrialField({
  name,
  label,
  value,
  commitKnob,
}: {
  name: string
  label: string
  value: string
  commitKnob: (key: string, next: string) => void
}) {
  const commit = useCallback((next: string) => commitKnob(name, next), [commitKnob, name])
  const [draft, setDraft, flush] = useDraftParam(value, commit)
  return (
    <label>
      {label}
      <input
        type="text"
        inputMode="decimal"
        placeholder="线上"
        value={draft}
        onChange={(event) => setDraft(event.target.value)}
        onBlur={() => flush()}
      />
    </label>
  )
}

function TrialExplain({ data, onOpen }: { data: SearchResponse; onOpen: (id: string) => void }) {
  const box: SearchExplain | undefined = data.explain
  if (!box) return <p className="help">这次响应没有 explain。确认服务已接受 explain。</p>
  const weights = box.weights ?? {}
  const abstain = box.abstain
  const rejected = data.note === 'no_relevant_match' || abstain?.reason === 'no_relevant_match'
  const dropped = box.mmr_dropped ?? []
  return (
    <section className="card explain-panel">
      <h2>这次为什么是这些结果</h2>
      <p className="help">{box.trial ? '本次用了页面上的旋钮，没有写回配置。' : '本次用的是线上旋钮。'}</p>
      <p className="help">
        k {formatFactor(weights.rrf_k)} · 向量 {formatFactor(weights.dense)} · 关键词 {formatFactor(weights.bm25)} ·
        实体 {formatFactor(weights.graph)} · MMR λ {formatFactor(weights.mmr_lambda)} · 弃答门槛{' '}
        {formatFactor(weights.abstain_cosine_min)}
      </p>
      {abstain ? (
        <p className="help">
          本页最高原始余弦 {formatFactor(abstain.page_best)}，门槛 {formatFactor(abstain.floor)}
          {rejected ? '。低于门槛，note 为 no_relevant_match，结果已清空。' : '。没有因弃答清空。'}
        </p>
      ) : null}
      {data.note && data.note !== 'no_relevant_match' ? (
        <p className="help">
          note {data.note}
          {NOTE_LABELS[data.note] ? `（${NOTE_LABELS[data.note]}）` : ''}
        </p>
      ) : null}
      {dropped.length > 0 ? (
        <p className="help">
          MMR 没放进本页：
          {dropped.map((id) => (
            <button key={id} type="button" className="linkish" onClick={() => onOpen(id)}>
              {id}
            </button>
          ))}
        </p>
      ) : (
        <p className="help">MMR 没有丢掉本页之外的候选。</p>
      )}
    </section>
  )
}

function BriefCore({ items, onOpen }: { items: MemoryItem[]; onOpen: (id: string) => void }) {
  return (
    <section className="core-grid">
      {SLOTS.map((slot) => {
        const found = items.filter((item) => (item.slot === 'where' || item.slot === 'task' ? item.slot : 'who') === slot)
        return (
          <article key={slot} className="card">
            <h2>{SLOT_LABELS[slot]}</h2>
            {found.length === 0 ? <p>未设置</p> : null}
            {found.map((item) => (
              <div key={item.id}>
                <p className="pre">{item.memory || '未设置'}</p>
                {item.id ? (
                  <Button size="sm" onClick={() => onOpen(item.id)}>
                    查看
                  </Button>
                ) : null}
              </div>
            ))}
          </article>
        )
      })}
    </section>
  )
}
