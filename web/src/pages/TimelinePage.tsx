import { useCallback, useEffect, useState } from 'react'
import { errorText, isAbort, loadTimeline } from '../api.ts'
import { Banner } from '../components/Banner.tsx'
import { MemoryPanel } from '../components/MemoryPanel.tsx'
import { ProjectField } from '../components/ProjectField.tsx'
import { Button } from '../components/ui/Button.tsx'
import { ClearableInput } from '../components/ui/ClearableInput.tsx'
import { useDraftParam } from '../draft.ts'
import { formatStamp, isDay } from '../format.ts'
import { readFlag, useRoute } from '../route.tsx'
import { useSession } from '../session.tsx'
import type { TimelineResponse, TimelineVersion } from '../types.ts'

function utcDay(value: string | null | undefined): string {
  if (!value) return ''
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return ''
  return parsed.toISOString().slice(0, 10)
}

function dayIndex(day: string): number | null {
  if (!isDay(day)) return null
  return Math.floor(Date.parse(`${day}T00:00:00Z`) / 86_400_000)
}

function dayFromIndex(index: number): string {
  return new Date(index * 86_400_000).toISOString().slice(0, 10)
}

export function TimelinePage() {
  const { params, setQuery } = useRoute()
  const { token } = useSession()
  const project = params.get('project') ?? ''
  const entity = params.get('entity') ?? ''
  const asOf = params.get('as_of') ?? ''
  const includeGlobal = readFlag(params, 'include_global', true)
  const asOfInvalid = Boolean(asOf) && !isDay(asOf)
  const scopeBlocked = !includeGlobal && !project.trim()
  const commitProject = useCallback(
    (value: string) => setQuery({ project: value.trim() || null }),
    [setQuery],
  )
  const commitEntity = useCallback(
    (value: string) => setQuery({ entity: value.trim() || null }),
    [setQuery],
  )
  const [projectDraft, setProjectDraft, flushProject] = useDraftParam(project, commitProject)
  const [entityDraft, setEntityDraft, flushEntity] = useDraftParam(entity, commitEntity)
  const [data, setData] = useState<TimelineResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [reloadKey, setReloadKey] = useState(0)

  useEffect(() => {
    if (scopeBlocked || asOfInvalid) {
      setData(null)
      setLoading(false)
      return
    }
    const controller = new AbortController()
    setLoading(true)
    loadTimeline(
      {
        includeGlobal,
        ...(project.trim() ? { project: project.trim() } : {}),
        ...(entity.trim() ? { entity: entity.trim() } : {}),
        ...(asOf ? { asOf } : {}),
      },
      token,
      controller.signal,
    )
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
  }, [scopeBlocked, asOfInvalid, includeGlobal, project, entity, asOf, token, reloadKey])

  const earliest = utcDay(data?.earliest)
  const today = utcDay(new Date().toISOString())
  const start = earliest ? dayIndex(earliest) : null
  const end = today ? dayIndex(today) : null
  const span = start !== null && end !== null ? Math.max(0, end - start) : 0
  const selected = asOf && isDay(asOf) ? dayIndex(asOf) : end
  const sliderValue = start !== null && selected !== null ? Math.min(span, Math.max(0, selected - start)) : span

  const chains = data?.chains ?? []

  return (
    <div className="page wide">
      <section className="fields">
        <label className="project-label">
          <span className="sr-only">项目</span>
          <ProjectField
            value={projectDraft}
            onChange={setProjectDraft}
            onSelect={commitProject}
            onFlush={flushProject}
          />
        </label>
        <label className="grow">
          <span className="sr-only">实体</span>
          <ClearableInput
            value={entityDraft}
            aria-label="实体"
            placeholder="在正文里匹配"
            maxLength={80}
            onChange={setEntityDraft}
            onClear={() => setEntityDraft('')}
            onBlur={() => flushEntity()}
            clearLabel="清除实体筛选"
          />
        </label>
        <Button variant="primary" disabled={loading} onClick={() => setReloadKey((value) => value + 1)}>
          {loading ? '读取中' : '刷新'}
        </Button>
      </section>
      {start !== null && end !== null ? (
        <label className="timeline-slider">
          <span>
            回看 {asOf && isDay(asOf) ? asOf : '现在'}
            <span className="help"> {earliest} → {today}</span>
          </span>
          <input
            type="range"
            min={0}
            max={span}
            step={1}
            value={sliderValue}
            aria-label="回看日期"
            onChange={(event) => {
              const next = dayFromIndex(start + Number(event.target.value))
              const atNow = end !== null && next === dayFromIndex(end)
              setQuery({ as_of: atNow ? null : next }, 'replace')
            }}
          />
        </label>
      ) : null}
      {scopeBlocked ? <Banner text="范围只有项目但没填 project。这次没有发请求。" /> : null}
      {asOfInvalid ? <Banner tone="bad" text="回看日期需要是 YYYY-MM-DD，这次没有发请求。" /> : null}
      {error ? <Banner tone="bad" text={error} /> : null}
      {data?.truncated ? (
        <Banner text="这次只扫了前 2000 条，时间线不完整。缩小项目范围后再看。" />
      ) : null}
      {data?.note === 'qdrant_unavailable' ? <Banner text="向量库不可用，时间线是空的。" /> : null}
      {!loading && !error && !scopeBlocked && !asOfInvalid && chains.length === 0 ? (
        <p className="help">这个范围内没有版本链。</p>
      ) : null}
      <div className="timeline">
        {chains.map((chain) => (
          <section key={chain.id} className="timeline-chain">
            {chain.versions.map((version, index) => (
              <VersionCard
                key={version.id}
                version={version}
                linked={index > 0}
                onOpen={() => setQuery({ id: version.id })}
              />
            ))}
          </section>
        ))}
      </div>
      <MemoryPanel
        id={params.get('id')}
        presentation="drawer"
        onClose={() => setQuery({ id: null })}
        onOpenId={(next) => setQuery({ id: next })}
        onChanged={() => setReloadKey((value) => value + 1)}
      />
    </div>
  )
}

function VersionCard({
  version,
  linked,
  onOpen,
}: {
  version: TimelineVersion
  linked: boolean
  onOpen: () => void
}) {
  const ended = version.invalid_at || version.valid_to
  return (
    <>
      {linked ? <span className="timeline-arrow" aria-hidden="true">→</span> : null}
      <button type="button" className={version.active ? 'timeline-version active' : 'timeline-version'} onClick={onOpen}>
        <time>{formatStamp(version.valid_from || version.created_at)}</time>
        <p>{version.excerpt || '—'}</p>
        <span className="help">
          {version.active ? '当时有效' : '当时无效'}
          {ended ? ` · 失效 ${formatStamp(ended)}` : ''}
          {version.category ? ` · ${version.category}` : ''}
        </span>
      </button>
    </>
  )
}
