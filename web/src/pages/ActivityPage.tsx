import { useEffect, useRef, useState } from 'react'
import { errorText, isAbort, loadDay } from '../api.ts'
import { Banner } from '../components/Banner.tsx'
import { Pager } from '../components/Pager.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Select } from '../components/ui/Select.tsx'
import { Tag } from '../components/ui/Tag.tsx'
import { PAGE_SIZES, PAGE_SIZE_DEFAULT } from '../constants.ts'
import { useDictionaries } from '../dictionaries.tsx'
import {
  dayHours,
  formatMilliseconds,
  formatTime,
  isDay,
  redactionTitle,
  scopeLabel,
  today,
} from '../format.ts'
import { useRoute } from '../route.tsx'
import { useSession } from '../session.tsx'
import type { DayReport } from '../types.ts'

function pageSizeOf(params: URLSearchParams): number {
  const value = Number(params.get('page_size'))
  return PAGE_SIZES.some((item) => item === value) ? value : PAGE_SIZE_DEFAULT
}

export function ActivityPage() {
  const { params, setQuery } = useRoute()
  const { token } = useSession()
  const { label, items } = useDictionaries()
  const outcomeItems = items('activity_outcome')
  const outcomeValues: string[] =
    outcomeItems.length > 0
      ? ['all', ...outcomeItems.filter((item) => item.value !== 'all').map((item) => item.value)]
      : ['all', 'ok', 'failed']
  const queryKey = params.toString()
  const [report, setReport] = useState<DayReport | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [showHours, setShowHours] = useState(false)
  // 后端按时间升序分页，这里缓存每个筛选条件的总页数，用来把展示页换算成后端倒序页。
  const pagesRef = useRef(new Map<string, number>())

  const rawDay = params.get('day')
  const dayInvalid = Boolean(rawDay) && !isDay(rawDay ?? '')
  const day = rawDay && isDay(rawDay) ? rawDay : today()
  const tool = params.get('tool') || 'all'
  const outcomeParam = params.get('outcome')
  const outcome = outcomeParam === 'ok' || outcomeParam === 'failed' ? outcomeParam : 'all'
  const pageRaw = Number(params.get('page'))
  const page = Number.isInteger(pageRaw) && pageRaw >= 1 ? pageRaw : 1
  const pageSize = pageSizeOf(params)

  useEffect(() => {
    if (dayInvalid) {
      setLoading(false)
      setReport(null)
      setError('日期需要是 YYYY-MM-DD，这次没有发请求。')
      return
    }
    const controller = new AbortController()
    setLoading(true)
    // 列表默认最新在前：后端按升序分页，所以把展示页映射到后端倒序页，再把这一页反序。
    const cacheKey = `${day}|${tool}|${outcome}|${pageSize}`
    const fetchPage = (target: number) =>
      loadDay(day, token, controller.signal, { page: target, pageSize, tool, outcome })
    const settle = (next: DayReport) => {
      const pages = next.pagination?.total_pages ?? 1
      pagesRef.current.set(cacheKey, pages)
      const shown = Math.min(Math.max(1, page), pages)
      const events = next.events ?? []
      setReport({
        ...next,
        events: [...events].reverse(),
        pagination: next.pagination
          ? { ...next.pagination, page: shown, has_prev: shown > 1, has_next: shown < pages }
          : next.pagination,
      })
      setError(null)
      setLoading(false)
    }
    const fail = (reason: unknown) => {
      if (isAbort(reason) || controller.signal.aborted) return
      setReport(null)
      setError(errorText(reason))
      setLoading(false)
    }
    const backendPage = (pages: number) => Math.max(1, pages - page + 1)
    const known = pagesRef.current.get(cacheKey)
    if (known) {
      fetchPage(backendPage(known))
        .then((next) => {
          if (controller.signal.aborted) return
          // 总页数变了（新增了调用），按新的页数重新取一次，避免漏掉最新的一页。
          const pages = next.pagination?.total_pages ?? 1
          if (pages !== known) {
            return fetchPage(backendPage(pages)).then((again) => {
              if (!controller.signal.aborted) settle(again)
            })
          }
          settle(next)
          return null
        })
        .catch(fail)
    } else {
      // 第一次不知道总页数，先取一页拿到 total_pages，再补一次目标页。
      fetchPage(1)
        .then((first) => {
          if (controller.signal.aborted) return null
          const pages = first.pagination?.total_pages ?? 1
          pagesRef.current.set(cacheKey, pages)
          const target = backendPage(pages)
          if (target === 1) {
            settle(first)
            return null
          }
          return fetchPage(target).then((next) => {
            if (!controller.signal.aborted) settle(next)
          })
        })
        .catch(fail)
    }
    return () => controller.abort()
  }, [day, dayInvalid, token, page, pageSize, tool, outcome, queryKey, reloadKey])

  const events = report?.events ?? []
  const tools = report?.tools ?? []
  const pagination = report?.pagination
  const hours = dayHours(report?.hours)
  const peak = Math.max(1, ...hours)
  const filtered = tool !== 'all' || outcome !== 'all'
  const empty = loading
    ? '正在读取…'
    : error
      ? '没有可显示的记录。'
      : filtered && (report?.summary.total ?? 0) > 0
        ? '没有符合当前筛选的调用。这些记录是被筛掉的，不是这一天没有调用。'
        : (report?.summary.total ?? 0) > 0
          ? '这一页没有记录。'
          : '这一天还没有调用。记录从服务开启后开始，不回放旧日志。'

  return (
    <div className="page wide">
      <section className="toolbar">
        <label className="day">
          日期
          <input
            type="date"
            value={dayInvalid ? '' : day}
            max={today()}
            list="known-days"
            onChange={(event) =>
              setQuery({
                day: event.target.value || null,
                tool: null,
                outcome: null,
                page: null,
              })
            }
          />
        </label>
        <datalist id="known-days">
          {(report?.days ?? []).map((item) => (
            <option key={item} value={item} />
          ))}
        </datalist>
        <label>
          工具
          <Select
            value={tool}
            ariaLabel="工具"
            onChange={(next) => setQuery({ tool: next === 'all' ? null : next, page: null })}
            options={[
              { value: 'all', label: '全部' },
              ...(tools.includes(tool) || tool === 'all' ? tools : [...tools, tool]).map((name) => ({
                value: name,
                label: name,
              })),
            ]}
          />
        </label>
        <div className="segmented" role="group" aria-label="处理结果">
          {outcomeValues.map((value) => (
            <button
              key={value}
              type="button"
              aria-pressed={outcome === value}
              onClick={() => setQuery({ outcome: value === 'all' ? null : value, page: null })}
            >
              {label('activity_outcome', value, value === 'all' ? '全部' : value === 'ok' ? '成功' : '失败')}
            </button>
          ))}
        </div>
        <Button
          variant="primary"
          className="refresh"
          onClick={() => setReloadKey((value) => value + 1)}
          disabled={loading}
        >
          {loading ? '读取中' : '刷新'}
        </Button>
      </section>

      {error ? <Banner tone="bad" text={error} /> : null}
      {report?.truncated ? (
        <p className="banner">这一天的记录很长，表格和小时分布只显示最近 2000 条。上方的总数仍是全天。</p>
      ) : null}

      <section className="overview card">
        <header className="overview-head">
          <h2>当日概览</h2>
          <button
            type="button"
            className="hours-toggle"
            aria-expanded={showHours}
            aria-controls="hours-chart"
            onClick={() => setShowHours((value) => !value)}
          >
            <span>{showHours ? '收起小时分布' : '小时分布'}</span>
            <span className={`chevron${showHours ? ' open' : ''}`} aria-hidden="true">
              <svg width="12" height="12" viewBox="0 0 12 12" fill="none">
                <path
                  d="M2.75 4.5 6 7.75l3.25-3.25"
                  stroke="currentColor"
                  strokeWidth="1.6"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </svg>
            </span>
          </button>
        </header>

        <section className="stats stats-activity">
          <article>
            <span>全天</span>
            <strong>{report?.summary.total ?? '—'}</strong>
          </article>
          <article>
            <span>成功</span>
            <strong className="good">{report?.summary.ok ?? '—'}</strong>
          </article>
          <article>
            <span>失败</span>
            <strong className="bad">{report?.summary.failed ?? '—'}</strong>
          </article>
          <article title={redactionTitle(report?.summary.redaction_kinds)}>
            <span>脱敏</span>
            <strong>{report?.summary.redacted ?? '—'}</strong>
          </article>
        </section>

        {showHours ? (
          <section className="hours" id="hours-chart" aria-label="按小时">
            {hours.map((count, hour) => (
              <div key={hour} className="hour">
                <span
                  style={{ height: count === 0 ? '2px' : `${Math.max(8, (count / peak) * 100)}%` }}
                  title={`${hour} 时 ${count} 次`}
                />
                {hour % 6 === 0 ? <small>{hour}</small> : <small />}
              </div>
            ))}
          </section>
        ) : null}

        <section className="tools">
          {Object.entries(report?.summary.by_tool ?? {})
            .sort(([left], [right]) => left.localeCompare(right))
            .map(([name, stat], index) => (
              <button
                key={name}
                type="button"
                className={`${tool === name ? 'on ' : ''}tone-${(index % 6) + 1}`}
                onClick={() => setQuery({ tool: tool === name ? null : name, page: null })}
              >
                <span>{name}</span>
                <b>{stat.total}</b>
                {stat.failed > 0 ? <em>{stat.failed} 失败</em> : <em>全部成功</em>}
              </button>
            ))}
        </section>
      </section>

      <div className="table-wrap">
        <table className="activity">
          <thead>
            <tr>
              <th>时间</th>
              <th>工具</th>
              <th>范围</th>
              <th>处理</th>
              <th>耗时 ms</th>
            </tr>
          </thead>
          <tbody>
            {events.length === 0 ? (
              <tr>
                <td colSpan={5} className="empty">
                  {empty}
                </td>
              </tr>
            ) : (
              events.map((event, index) => (
                <tr key={`${event.at}-${event.tool}-${index}`} className={event.ok ? '' : 'failed'}>
                  <td className="time">{formatTime(event.at)}</td>
                  <td className="tool" title={event.tool}>
                    <Tag tone="primary" className="tag--truncate">
                      {event.tool}
                    </Tag>
                  </td>
                  <td className="scope" title={event.project || event.scope || undefined}>
                    {scopeLabel(event) === '—' ? (
                      '—'
                    ) : (
                      <Tag className="tag--truncate">{scopeLabel(event)}</Tag>
                    )}
                  </td>
                  <td>
                    <div className="clip">{event.detail || '—'}</div>
                  </td>
                  <td className="time">{formatMilliseconds(event.elapsed_ms)}</td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      <Pager
        page={pagination?.page ?? page}
        pages={pagination?.total_pages ?? 1}
        total={pagination?.total ?? 0}
        pageSize={pagination?.page_size ?? pageSize}
        hasPrev={Boolean(pagination?.has_prev)}
        hasNext={Boolean(pagination?.has_next)}
        loading={loading}
        onPrev={() => setQuery({ page: String(Math.max(1, (pagination?.page ?? page) - 1)) })}
        onNext={() => setQuery({ page: String((pagination?.page ?? page) + 1) })}
        onPage={(target) => setQuery({ page: String(target) })}
        onPageSize={(size) =>
          setQuery({ page_size: size === PAGE_SIZE_DEFAULT ? null : String(size), page: null })
        }
      />
    </div>
  )
}
