import { useCallback, useEffect, useState } from 'react'
import { errorText, isAbort, listMemories } from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { MemoryPanel } from '../components/MemoryPanel.tsx'
import { MemoryTable } from '../components/MemoryTable.tsx'
import { ProjectField } from '../components/ProjectField.tsx'
import { Pager } from '../components/Pager.tsx'
import { ScopeSelect } from '../components/ScopeSelect.tsx'
import { Button } from '../components/ui/Button.tsx'
import { ClearableInput } from '../components/ui/ClearableInput.tsx'
import { Select } from '../components/ui/Select.tsx'
import {
  CATEGORIES,
  CATEGORY_LABELS,
  MEMORY_STATUSES,
  MEMORY_STATUS_LABELS,
  PAGE_SIZES,
  PAGE_SIZE_DEFAULT,
  SCOPE_ONLY,
} from '../constants.ts'
import { useDictionaries } from '../dictionaries.tsx'
import { useDraftParam } from '../draft.ts'
import { isDay, isMemoryActive, isMemoryCold, isMemoryPrivate } from '../format.ts'
import { readFlag, useRoute } from '../route.tsx'
import { useSession } from '../session.tsx'
import type { MemoryItem } from '../types.ts'

function limitOf(params: URLSearchParams): number {
  const value = Number(params.get('limit'))
  return PAGE_SIZES.some((item) => item === value) ? value : PAGE_SIZE_DEFAULT
}

export function MemoriesPage() {
  const { params, setQuery } = useRoute()
  const { token } = useSession()
  const { label, items } = useDictionaries()
  const statusItems = items('memory_status')
  const statusValues =
    statusItems.length > 0
      ? MEMORY_STATUSES.filter((item) => statusItems.some((entry) => entry.value === item))
      : MEMORY_STATUSES
  const queryKey = params.toString()
  const project = params.get('project') ?? ''
  const allProjects = readFlag(params, 'all_projects', false)
  const includeGlobal = readFlag(params, 'include_global', true)
  const includeCold = readFlag(params, 'include_cold', false)
  const includePrivate = readFlag(params, 'include_private', false)
  const onlyRaw = params.get('only')
  const only: (typeof SCOPE_ONLY)[number] | '' = SCOPE_ONLY.some((item) => item === onlyRaw)
    ? (onlyRaw as (typeof SCOPE_ONLY)[number])
    : ''
  const commitProject = useCallback(
    (value: string) => {
      const trimmed = value.trim()
      const plainScope = !includeCold && !includePrivate && !only
      setQuery({
        project: trimmed || null,
        all_projects: null,
        offset: null,
        ...(trimmed && includeGlobal && plainScope ? { include_global: '0' } : {}),
        ...(!trimmed && !includeGlobal && plainScope ? { include_global: null } : {}),
      })
    },
    [setQuery, includeGlobal, includeCold, includePrivate, only],
  )
  const selectAllProjects = useCallback(() => {
    setQuery({ project: null, all_projects: '1', include_global: null, offset: null })
  }, [setQuery])
  const [projectDraft, setProjectDraft, flushProject] = useDraftParam(project, commitProject)
  const tags = params.get('tags') ?? ''
  const commitTags = useCallback(
    (value: string) => setQuery({ tags: value.trim() || null, offset: null }),
    [setQuery],
  )
  const [tagsDraft, setTagsDraft, flushTags] = useDraftParam(tags, commitTags)
  const keyword = params.get('keyword') ?? ''
  const commitKeyword = useCallback(
    (value: string) => setQuery({ keyword: value.trim() || null, offset: null }),
    [setQuery],
  )
  const [keywordDraft, setKeywordDraft, flushKeyword] = useDraftParam(keyword, commitKeyword)
  const [rows, setRows] = useState<MemoryItem[]>([])
  const [total, setTotal] = useState(0)
  const [error, setError] = useState<string | null>(null)
  const [blocked, setBlocked] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [reloadKey, setReloadKey] = useState(0)

  const category = params.get('category') ?? ''
  const asOf = params.get('as_of') ?? ''
  const statusRaw = params.get('status')
  const status: 'all' | (typeof MEMORY_STATUSES)[number] =
    statusRaw && MEMORY_STATUSES.some((item) => item === statusRaw)
      ? (statusRaw as (typeof MEMORY_STATUSES)[number])
      : 'all'
  const limit = limitOf(params)
  const offsetRaw = Number(params.get('offset'))
  const offset = Number.isInteger(offsetRaw) && offsetRaw >= 0 ? offsetRaw : 0
  const categoryInvalid = Boolean(category) && !CATEGORIES.some((item) => item === category)
  const asOfInvalid = Boolean(asOf) && !isDay(asOf)
  const scopeBlocked = !includeGlobal && !project.trim() && !allProjects

  useEffect(() => {
    if (scopeBlocked) {
      setBlocked('「仅当前项目」需要填写项目。')
      setRows([])
      setTotal(0)
      setError(null)
      setLoading(false)
      return
    }
    if (categoryInvalid || asOfInvalid) {
      setBlocked(null)
      setRows([])
      setError(categoryInvalid ? '类别无效。' : '日期格式为 YYYY-MM-DD。')
      setLoading(false)
      return
    }
    const controller = new AbortController()
    setLoading(true)
    setBlocked(null)
    listMemories(
      {
        project: allProjects ? undefined : project.trim() || undefined,
        allProjects,
        includeGlobal,
        includeCold,
        includePrivate,
        category: category || undefined,
        tags: tags || undefined,
        keyword: keyword || undefined,
        asOf: asOf || undefined,
        limit,
        offset,
      },
      token,
      controller.signal,
    )
      .then((next) => {
        if (controller.signal.aborted) return
        setRows(next.results ?? [])
        setTotal(next.total ?? 0)
        setError(null)
        setLoading(false)
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setRows([])
        setTotal(0)
        setError(errorText(reason))
        setLoading(false)
      })
    return () => controller.abort()
  }, [
    scopeBlocked,
    categoryInvalid,
    asOfInvalid,
    project,
    allProjects,
    includeGlobal,
    includeCold,
    includePrivate,
    category,
    tags,
    keyword,
    asOf,
    limit,
    offset,
    token,
    queryKey,
    reloadKey,
  ])

  // 状态、「只看冷藏/私密」都只作用于当前页：服务端没有这些参数，不参与 total 和翻页计算。
  const scopeRows =
    only === 'cold'
      ? rows.filter((row) => isMemoryCold(row))
      : only === 'private'
        ? rows.filter((row) => isMemoryPrivate(row))
        : rows
  const visibleRows =
    status === 'all' ? scopeRows : scopeRows.filter((row) => (status === 'active') === isMemoryActive(row))
  const page = Math.floor(offset / limit) + 1
  const pages = Math.max(1, Math.ceil(total / limit))
  const goPage = (target: number) => {
    const next = Math.max(1, Math.min(pages, target))
    setQuery({ offset: next === 1 ? null : String((next - 1) * limit) })
    requestAnimationFrame(() => {
      document.getElementById('mem-list')?.scrollIntoView({ block: 'start' })
    })
  }
  const otherFilters = Boolean(category || tags || keyword || asOf || project || !includeGlobal)
  const empty = loading
    ? '正在读取…'
    : blocked
      ? blocked
      : error
        ? '没有可显示的记录。'
        : rows.length > 0 && visibleRows.length === 0
          ? only === 'cold'
            ? '本页无冷藏记忆。'
            : only === 'private'
              ? '本页无私密记忆。'
              : `本页无「${label('memory_status', status, MEMORY_STATUS_LABELS[status])}」状态记录。`
          : !includePrivate && !includeCold
            ? '私密和冷藏记忆默认隐藏，请在「范围」中开启。'
            : otherFilters
              ? '当前筛选没有匹配的记忆。'
              : '没有记录。'

  return (
    <div className="page wide">
      <section className="fields">
        <label className="project-label">
          <span className="sr-only">项目</span>
          <ProjectField
            value={projectDraft}
            placeholder={allProjects ? '全部项目' : '留空为 global'}
            allProjects={allProjects}
            onChange={setProjectDraft}
            onSelect={commitProject}
            onSelectAll={selectAllProjects}
            onFlush={flushProject}
          />
        </label>
        <label className="grow">
          <span className="sr-only">正文</span>
          <ClearableInput
            value={keywordDraft}
            aria-label="正文"
            placeholder="按正文内容搜索"
            onChange={setKeywordDraft}
            onClear={() => setKeywordDraft('')}
            onBlur={() => flushKeyword()}
            onKeyDown={(event) => {
              if (event.key === 'Enter') flushKeyword()
            }}
            clearLabel="清除正文搜索"
          />
        </label>
        <label>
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
        <label>
          <span className="sr-only">标签</span>
          <ClearableInput
            value={tagsDraft}
            placeholder="标签，逗号分隔"
            aria-label="标签"
            onChange={setTagsDraft}
            onClear={() => setTagsDraft('')}
            onBlur={() => flushTags()}
            onKeyDown={(event) => {
              if (event.key === 'Enter') flushTags()
            }}
            clearLabel="清除标签筛选"
          />
        </label>
        <label>
          回看日期
          <input
            type="date"
            value={asOfInvalid ? '' : asOf}
            onChange={(event) => setQuery({ as_of: event.target.value || null, offset: null })}
          />
        </label>
        <label>
          状态
          <Select
            value={status}
            ariaLabel="状态"
            onChange={(next) => setQuery({ status: next === 'all' ? null : next, offset: null })}
            options={[
              { value: 'all', label: label('memory_status', 'all', '全部') },
              ...statusValues.map((item) => ({
                value: item,
                label: label('memory_status', item, MEMORY_STATUS_LABELS[item]),
              })),
            ]}
          />
        </label>
        <ScopeSelect
          includeGlobal={includeGlobal}
          includeCold={includeCold}
          includePrivate={includePrivate}
          only={only}
          onChange={setQuery}
        />
        <Button variant="primary" className="refresh" disabled={loading} onClick={() => setReloadKey((value) => value + 1)}>
          {loading ? '读取中' : '刷新'}
        </Button>
      </section>
      {blocked ? <Banner text={blocked} /> : null}
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <MemoryTable
        rows={visibleRows}
        empty={empty}
        anchorId="mem-list"
        onOpen={(id) => setQuery({ id })}
      />
      <Pager
        page={page}
        pages={pages}
        total={total}
        pageSize={limit}
        hasPrev={offset > 0}
        hasNext={offset + rows.length < total}
        loading={loading}
        onPrev={() => goPage(page - 1)}
        onNext={() => goPage(page + 1)}
        onPage={goPage}
        onPageSize={(size) =>
          setQuery({ limit: size === PAGE_SIZE_DEFAULT ? null : String(size), offset: null })
        }
      />
      <MemoryPanel
        id={params.get('id')}
        presentation="modal"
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
