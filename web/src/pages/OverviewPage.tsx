import { useEffect, useState } from 'react'
import { Banner } from '../components/Banner.tsx'
import { HealthCards } from '../components/HealthCards.tsx'
import { Button } from '../components/ui/Button.tsx'
import { errorText, isAbort, loadSummary } from '../api.ts'
import { isDay, redactionTitle, today } from '../format.ts'
import { useRoute } from '../route.tsx'
import { useSession } from '../session.tsx'
import type { Summary } from '../types.ts'

const MISSING: Record<string, string> = {
  llm: '语言模型',
  embedding: '嵌入',
  qdrant: '向量数据库',
}

export function OverviewPage() {
  const { params, setQuery } = useRoute()
  const session = useSession()
  const queryKey = params.toString()
  const [local, setLocal] = useState<Summary | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [reloadKey, setReloadKey] = useState(0)

  const rawDay = params.get('day')
  const dayInvalid = Boolean(rawDay) && !isDay(rawDay ?? '')
  const day = rawDay && isDay(rawDay) ? rawDay : session.activity?.day || today()
  const shared = !rawDay || rawDay === session.activity?.day

  useEffect(() => {
    if (shared || dayInvalid) return
    const controller = new AbortController()
    setLoading(true)
    loadSummary(day, session.token, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return
        setLocal(next)
        setError(next.ok === false ? next.error || next.health?.error || '健康检查没有通过。' : null)
        setLoading(false)
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setLocal(null)
        setError(errorText(reason))
        setLoading(false)
      })
    return () => controller.abort()
  }, [shared, dayInvalid, day, session.token, queryKey, reloadKey])

  const summary = shared ? { health: session.health ?? undefined, activity: session.activity ?? undefined } : local
  const health = summary?.health
  const activity = summary?.activity
  const shownError = dayInvalid
    ? '日期需要是 YYYY-MM-DD，这次没有发请求。'
    : shared
      ? session.healthError
      : error
  const busy = dayInvalid ? false : shared ? session.loading : loading

  return (
    <div className="page">
      <section className="toolbar">
        <label className="day">
          日期
          <input
            type="date"
            value={dayInvalid ? '' : day}
            max={today()}
            onChange={(event) => setQuery({ day: event.target.value || null })}
          />
        </label>
        <Button
          variant="primary"
          className="refresh"
          disabled={busy}
          onClick={() => {
            if (shared) session.refreshHealth()
            else setReloadKey((value) => value + 1)
          }}
        >
          {busy ? '读取中' : '刷新'}
        </Button>
      </section>
      {shownError ? <Banner tone="bad" text={shownError} /> : null}
      {health?.available === false ? (
        <Banner
          tone="bad"
          text={`服务还不可用，缺少${(health.missing ?? []).map((item) => MISSING[item] ?? item).join('、') || '必要配置'}。到配置管理里补上，然后重启。`}
        />
      ) : null}
      <section className="stats stats-activity">
        <article>
          <span>全天</span>
          <strong>{activity?.summary.total ?? '—'}</strong>
        </article>
        <article>
          <span>成功</span>
          <strong className="good">{activity?.summary.ok ?? '—'}</strong>
        </article>
          <article>
            <span>失败</span>
            <strong className="bad">{activity?.summary.failed ?? '—'}</strong>
          </article>
          <article title={redactionTitle(activity?.summary.redaction_kinds)}>
            <span>脱敏</span>
            <strong>{activity?.summary.redacted ?? '—'}</strong>
          </article>
        </section>
      {health ? <HealthCards health={health} /> : busy ? <p className="empty">正在读取…</p> : null}
    </div>
  )
}
