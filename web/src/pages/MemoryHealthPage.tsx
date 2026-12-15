import { useCallback, useEffect, useState } from 'react'
import { errorText, isAbort, loadMemoryBoard, type MemoryBoard } from '../api.ts'
import { Banner } from '../components/Banner.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Card } from '../components/ui/Card.tsx'
import { useSession } from '../session.tsx'

const REASONS: Record<string, string> = {
  low_trust: '低可信',
  confidence: '置信度',
}

function countOf(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0
}

function boardError(error: unknown): string {
  const text = errorText(error)
  if (text === 'memory health scan failed') return '记忆健康扫描失败。'
  return text
}

function reasonRows(board: MemoryBoard): { key: string; label: string; count: number }[] {
  const raw = board.staging?.by_reason
  if (!raw || typeof raw !== 'object') return []
  return Object.entries(raw)
    .map(([key, count]) => ({ key, label: REASONS[key] ?? key, count: countOf(count) }))
    .sort((left, right) => right.count - left.count || left.label.localeCompare(right.label, 'zh'))
}

export function MemoryHealthPage() {
  const { token } = useSession()
  const [board, setBoard] = useState<MemoryBoard | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadMemoryBoard(token, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return
        setBoard(next)
        setError(null)
        setLoading(false)
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setBoard(null)
        setError(boardError(reason))
        setLoading(false)
      })
    return () => controller.abort()
  }, [token, reloadKey])

  const reasons = board ? reasonRows(board) : []
  const orphansOn = board?.orphans?.enabled === true
  const orphanCount = countOf(board?.orphans?.count)

  return (
    <div className="page">
      <div className="page-actions">
        <Button variant="primary" className="refresh" disabled={loading} onClick={refresh}>
          {loading ? '读取中' : '刷新'}
        </Button>
      </div>
      {error ? <Banner tone="bad" text={error} /> : null}
      {board ? (
        <>
          <section className="stats" aria-label="记忆健康计数">
            <article>
              <span>从未访问</span>
              <strong>{countOf(board.never_accessed)}</strong>
            </article>
            <article>
              <span>暂存</span>
              <strong>{countOf(board.staging?.total)}</strong>
            </article>
            <article>
              <span>已过期</span>
              <strong>{countOf(board.expired)}</strong>
            </article>
            <article>
              <span>冲突</span>
              <strong className={countOf(board.conflicts) > 0 ? 'bad' : undefined}>
                {countOf(board.conflicts)}
              </strong>
            </article>
          </section>
          <section className="maint health-panels">
            <Card title="暂存原因">
              {reasons.length === 0 ? (
                <p className="muted-hint">没有暂存记忆。</p>
              ) : (
                <ul className="config-list">
                  {reasons.map((row) => (
                    <li key={row.key}>
                      {row.label}：{row.count}
                    </li>
                  ))}
                </ul>
              )}
            </Card>
            <Card title="图谱孤儿">
              <p className="muted-hint">
                {orphansOn
                  ? orphanCount === 0
                    ? '图谱片段都能对上记忆库里的记录。'
                    : `有 ${orphanCount} 条图谱片段在记忆库里找不到对应记录。`
                  : '图谱未开启，这一项不计数。'}
              </p>
            </Card>
          </section>
        </>
      ) : loading ? (
        <p className="empty">正在读取…</p>
      ) : null}
    </div>
  )
}
