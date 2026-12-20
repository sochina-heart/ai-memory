import { useCallback, useEffect, useState } from 'react'
import {
  decideConflict,
  errorText,
  isAbort,
  loadConflictReview,
  loadEvalAnswer,
  loadGapClusters,
  loadInjections,
  sendInjectionReview,
  startConflictReview,
  startEvalAnswer,
  startGapClusters,
  type ConflictReviewView,
  type ConflictSuggestion,
  type EvalAnswerView,
  type GapClusterView,
  type InjectionView,
} from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { ConfirmDialog } from '../components/ConfirmDialog.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Card } from '../components/ui/Card.tsx'
import { Tabs } from '../components/ui/Tabs.tsx'
import { Tag, type TagTone } from '../components/ui/Tag.tsx'
import { readEnum, useRoute } from '../route.tsx'
import { useSession } from '../session.tsx'

const VIEWS = [
  { value: 'answer', label: '答案评测' },
  { value: 'gaps', label: '缺口聚类' },
  { value: 'conflicts', label: '冲突建议' },
  { value: 'injections', label: '注入标记' },
] as const

const VALUES = VIEWS.map((item) => item.value)

function countOf(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0
}

function textOf(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function usePoll(running: boolean | undefined, refresh: () => void) {
  useEffect(() => {
    if (!running) return
    const timer = window.setInterval(refresh, 5000)
    return () => window.clearInterval(timer)
  }, [running, refresh])
}

function verdictTone(verdict: string): TagTone {
  if (verdict === 'correct') return 'success'
  if (verdict === 'partial') return 'warning'
  if (verdict === 'wrong' || verdict === 'missing') return 'danger'
  return 'info'
}

const VERDICT_LABEL: Record<string, string> = {
  correct: '正确',
  partial: '部分',
  wrong: '错误',
  missing: '未答',
  review: '待人工',
}

function AnswerPanel() {
  const { token } = useSession()
  const [view, setView] = useState<EvalAnswerView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [busy, setBusy] = useState(false)

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])
  usePoll(view?.running, refresh)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadEvalAnswer(token, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return
        setView(next)
        setError(null)
        setLoading(false)
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setError(errorText(reason))
        setLoading(false)
      })
    return () => controller.abort()
  }, [token, reloadKey])

  async function run() {
    setBusy(true)
    try {
      const next = await startEvalAnswer(token)
      setView(next)
      setError(null)
      setNotice(next.text ?? '答案评测已开始')
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  if (error) return <Banner tone="bad" text={error} />
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有答案级评测数据。'}</p>

  const summary = view.summary
  return (
    <>
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <div className="page-actions">
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '评测中…' : '运行答案评测'}
        </Button>
      </div>
      <section className="stats" aria-label="答案级评测摘要">
        <article>
          <span>题数</span>
          <strong>{countOf(summary.queries)}</strong>
        </article>
        <article>
          <span>正确</span>
          <strong className="good">{countOf(summary.correct)}</strong>
        </article>
        <article>
          <span>部分</span>
          <strong>{countOf(summary.partial)}</strong>
        </article>
        <article>
          <span>错误</span>
          <strong className={countOf(summary.wrong) > 0 ? 'bad' : undefined}>
            {countOf(summary.wrong)}
          </strong>
        </article>
        <article>
          <span>检索未命中</span>
          <strong className={countOf(summary.retrieval_recall) === 0 ? 'bad' : undefined}>
            {Math.round((1 - Number(summary.retrieval_recall ?? 0)) * 1000) / 10}%
          </strong>
        </article>
        <article>
          <span>答案准确率</span>
          <strong>{Math.round(Number(summary.accuracy ?? 0) * 1000) / 10}%</strong>
        </article>
      </section>
      <p className="muted-hint">
        {textOf(view.meta.ran_at) ? `上次运行 ${textOf(view.meta.ran_at)} · ` : ''}
        模型 {textOf(summary.model) || textOf(view.meta.model) || '—'} · 取前{' '}
        {countOf(view.top_k)} 条 · 报告落在 data/ 目录，不改变召回标尺。
      </p>
      <Card title="逐题结果">
        {view.results.length === 0 ? (
          <p className="muted-hint">还没有报告。先运行一次评测。</p>
        ) : (
          <div className="table-wrap-new">
            <table className="models-table eval-record-table">
              <thead>
                <tr>
                  <th>问题</th>
                  <th>判定</th>
                  <th>命中</th>
                  <th>回答</th>
                  <th>依据</th>
                </tr>
              </thead>
              <tbody>
                {view.results.map((row) => (
                  <tr key={row.id}>
                    <td>
                      <div>{row.question}</div>
                      <div className="muted-hint">{row.id}</div>
                    </td>
                    <td>
                      <Tag tone={verdictTone(row.verdict)}>
                        {VERDICT_LABEL[row.verdict] ?? row.verdict}
                      </Tag>
                    </td>
                    <td>{row.rank > 0 ? `#${row.rank}` : '未命中'}</td>
                    <td>{row.answer}</td>
                    <td>
                      <div>{row.judge_reason || '—'}</div>
                      {row.citations.length > 0 ? (
                        <div className="muted-hint">引用 {row.citations.join(', ')}</div>
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
      <Card title="诊断">
        {view.diagnosis.length === 0 ? (
          <p className="muted-hint">没有需要提示的检索缺口或低质量问题。</p>
        ) : (
          <ul className="config-list">
            {view.diagnosis.map((item, index) => (
              <li key={`${item.kind}-${index}`}>
                {item.kind} · {item.memory_ids.join(', ')}
                {item.health ? ` · 巡检：${item.health}` : ''}
                {item.verdict ? ` · ${item.verdict}` : ''}
                {item.reason ? ` — ${item.reason}` : ''}
              </li>
            ))}
          </ul>
        )}
      </Card>
    </>
  )
}

function GapPanel() {
  const { token } = useSession()
  const [view, setView] = useState<GapClusterView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [busy, setBusy] = useState(false)

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])
  usePoll(view?.running, refresh)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadGapClusters(token, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return
        setView(next)
        setError(null)
        setLoading(false)
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setError(errorText(reason))
        setLoading(false)
      })
    return () => controller.abort()
  }, [token, reloadKey])

  async function run() {
    setBusy(true)
    try {
      const next = await startGapClusters(token)
      setView(next)
      setError(null)
      setNotice(next.text ?? '缺口聚类已开始')
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  if (error) return <Banner tone="bad" text={error} />
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有缺口聚类数据。'}</p>

  return (
    <>
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <div className="page-actions">
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '聚类中…' : '运行缺口聚类'}
        </Button>
      </div>
      <section className="stats" aria-label="检索缺口聚类摘要">
        <article>
          <span>取样缺口</span>
          <strong>{countOf(view.meta.source_count)}</strong>
        </article>
        <article>
          <span>主题簇</span>
          <strong>{countOf(view.meta.cluster_count)}</strong>
        </article>
        <article>
          <span>未归类</span>
          <strong>{countOf(view.meta.unclustered)}</strong>
        </article>
        <article>
          <span>回退</span>
          <strong className={view.meta.fallback === true ? 'bad' : undefined}>
            {view.meta.fallback === true ? '是' : '否'}
          </strong>
        </article>
      </section>
      <p className="muted-hint">
        {textOf(view.meta.ran_at) ? `上次运行 ${textOf(view.meta.ran_at)} · ` : ''}
        回看 {view.days} 天 · 最多 {view.limit} 条 · 查询已过凭证脱敏，结果只读。
      </p>
      <Card title="主题簇">
        {view.clusters.length === 0 ? (
          <p className="muted-hint">还没有聚类结果。先运行一次。</p>
        ) : (
          <ul className="config-list">
            {view.clusters.map((cluster, index) => (
              <li key={`${cluster.label}-${index}`}>
                <strong>{cluster.label}</strong> · {cluster.count} 条 · 编号{' '}
                {cluster.gap_ids.join(', ')}
                <div className="muted-hint">
                  {cluster.queries.join(' / ') || '没有代表查询'}
                </div>
                <div>{cluster.suggestion || '—'}</div>
              </li>
            ))}
          </ul>
        )}
      </Card>
    </>
  )
}

const ACTION_LABEL: Record<string, string> = {
  supersede: '取代',
  stale: '过时',
  conflict: '矛盾',
  duplicate: '重复',
  ignore: '忽略',
  review: '待人工',
}

function actionTone(action: string): TagTone {
  if (action === 'supersede' || action === 'stale') return 'warning'
  if (action === 'conflict' || action === 'review') return 'danger'
  if (action === 'duplicate') return 'primary'
  return 'info'
}

function ConflictPanel() {
  const { token } = useSession()
  const [view, setView] = useState<ConflictReviewView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [busy, setBusy] = useState(false)
  const [pending, setPending] = useState<{
    suggestion: ConflictSuggestion
    decision: 'accepted' | 'dismissed'
  } | null>(null)

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])
  usePoll(view?.running, refresh)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadConflictReview(token, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return
        setView(next)
        setError(null)
        setLoading(false)
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setError(errorText(reason))
        setLoading(false)
      })
    return () => controller.abort()
  }, [token, reloadKey])

  async function run() {
    setBusy(true)
    try {
      const next = await startConflictReview(token)
      setView(next)
      setError(null)
      setNotice(next.text ?? '冲突巡检已开始')
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  async function submit() {
    if (!pending) return
    setBusy(true)
    try {
      const next = await decideConflict(pending.suggestion.suggestion_id, pending.decision, token)
      setView(next)
      setError(null)
      setNotice(
        pending.decision === 'accepted'
          ? next.decided?.applied
            ? '已确认并标记失效。'
            : '已记录确认，记忆未改动。'
          : '已记录忽略。',
      )
      setPending(null)
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  if (error) return <Banner tone="bad" text={error} />
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有冲突巡检数据。'}</p>

  const meta = view.meta
  return (
    <>
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <div className="page-actions">
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '巡检中…' : '运行冲突巡检'}
        </Button>
      </div>
      <section className="stats" aria-label="冲突巡检摘要">
        <article>
          <span>候选对</span>
          <strong>{countOf(meta.pairs)}</strong>
        </article>
        <article>
          <span>建议取代</span>
          <strong className={countOf(meta.supersede) > 0 ? 'bad' : undefined}>
            {countOf(meta.supersede)}
          </strong>
        </article>
        <article>
          <span>过时</span>
          <strong>{countOf(meta.stale)}</strong>
        </article>
        <article>
          <span>矛盾</span>
          <strong>{countOf(meta.conflict)}</strong>
        </article>
        <article>
          <span>重复</span>
          <strong>{countOf(meta.duplicate)}</strong>
        </article>
      </section>
      <p className="muted-hint">
        {textOf(meta.ran_at) ? `上次运行 ${textOf(meta.ran_at)} · ` : ''}
        最多 {view.limit} 对 · 只出建议；确认「取代/过时」才会标失效侧，核心槽和受保护记忆不会被自动失效。
      </p>
      <Card title="建议">
        {view.suggestions.length === 0 ? (
          <p className="muted-hint">还没有建议。先运行一次巡检。</p>
        ) : (
          <div className="table-wrap-new">
            <table className="models-table eval-record-table">
              <thead>
                <tr>
                  <th>动作</th>
                  <th>两侧</th>
                  <th>建议</th>
                  <th>理由</th>
                  <th>状态</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {view.suggestions.map((item) => (
                  <tr key={item.suggestion_id}>
                    <td>
                      <Tag tone={actionTone(item.action)}>
                        {ACTION_LABEL[item.action] ?? item.action}
                      </Tag>
                    </td>
                    <td>
                      <div>{item.left_id}</div>
                      <div>{item.right_id}</div>
                      <div className="muted-hint">{item.source}</div>
                    </td>
                    <td>
                      <div>{item.suggested || '—'}</div>
                      {item.keep_id ? (
                        <div className="muted-hint">
                          保留 {item.keep_id}
                          {item.drop_id ? ` · 失效 ${item.drop_id}` : ''}
                        </div>
                      ) : null}
                    </td>
                    <td>{item.reason || '—'}</td>
                    <td>
                      {item.decision ? (
                        <Tag tone={item.decision.decision === 'accepted' ? 'success' : 'info'}>
                          {item.decision.decision === 'accepted' ? '已确认' : '已忽略'}
                        </Tag>
                      ) : (
                        <span className="muted-hint">待处理</span>
                      )}
                    </td>
                    <td>
                      {item.decision ? null : (
                        <div className="row-actions">
                          <Button
                            disabled={busy}
                            onClick={() => setPending({ suggestion: item, decision: 'accepted' })}
                          >
                            确认
                          </Button>
                          <Button
                            disabled={busy}
                            onClick={() => setPending({ suggestion: item, decision: 'dismissed' })}
                          >
                            忽略
                          </Button>
                        </div>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
      {pending ? (
        <ConfirmDialog
          title={pending.decision === 'accepted' ? '确认这条建议' : '忽略这条建议'}
          body={
            pending.decision === 'accepted'
              ? pending.suggestion.action === 'supersede' || pending.suggestion.action === 'stale'
                ? `会把 ${pending.suggestion.drop_id ?? '失效侧'} 标为已失效，并保留 ${pending.suggestion.keep_id ?? '保留侧'}。`
                : '只记录确认，不修改记忆。合并或改写请到记忆管理里操作。'
              : '只记录忽略，不修改记忆。'
          }
          confirmLabel={pending.decision === 'accepted' ? '确认' : '忽略'}
          danger={
            pending.decision === 'accepted' &&
            (pending.suggestion.action === 'supersede' || pending.suggestion.action === 'stale')
          }
          busy={busy}
          onConfirm={submit}
          onCancel={() => setPending(null)}
        />
      ) : null}
    </>
  )
}

function InjectionPanel() {
  const { token } = useSession()
  const [view, setView] = useState<InjectionView | null>(null)
  const [memoryId, setMemoryId] = useState('')
  const [queryId, setQueryId] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [busy, setBusy] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadInjections(token, controller.signal, queryId)
      .then((next) => {
        if (controller.signal.aborted) return
        setView(next)
        setError(null)
        setLoading(false)
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setError(errorText(reason))
        setLoading(false)
      })
    return () => controller.abort()
  }, [token, queryId, reloadKey])

  async function sendReview(id: string) {
    setBusy(id)
    try {
      await sendInjectionReview(id, token)
      setError(null)
      setNotice(`已把 ${id} 送入审核队列。`)
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy('')
    }
  }

  if (error) return <Banner tone="bad" text={error} />
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有注入检测记录。'}</p>

  return (
    <>
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <div className="review-filters">
        <label className="grow">
          记忆 id
          <input
            value={memoryId}
            maxLength={128}
            placeholder="按记忆 id 筛选"
            onChange={(event) => setMemoryId(event.target.value)}
          />
        </label>
        <div className="review-filter-actions">
          <Button
            variant="primary"
            className="refresh"
            onClick={() => {
              setQueryId(memoryId.trim())
              setReloadKey((value) => value + 1)
            }}
          >
            {loading ? '读取中' : '筛选'}
          </Button>
          <Button
            onClick={() => {
              setMemoryId('')
              setQueryId('')
              setReloadKey((value) => value + 1)
            }}
          >
            重置
          </Button>
        </div>
      </div>
      <section className="stats" aria-label="注入标记摘要">
        <article>
          <span>写入检测</span>
          <strong>{view.enabled.write ? '已开' : '关闭'}</strong>
        </article>
        <article>
          <span>检索检测</span>
          <strong>{view.enabled.search ? '已开' : '关闭'}</strong>
        </article>
        <article>
          <span>命中阈值</span>
          <strong>{Math.round(Number(view.threshold) * 100)}%</strong>
        </article>
        <article>
          <span>高风险阈值</span>
          <strong>{Math.round(Number(view.high) * 100)}%</strong>
        </article>
        <article>
          <span>记录数</span>
          <strong>{countOf(view.count)}</strong>
        </article>
      </section>
      <p className="muted-hint">只标记，不拒绝、不改写、不移出检索；需要人工复核时再点「送审」。</p>
      <Card title="检测记录">
        {view.records.length === 0 ? (
          <p className="muted-hint">暂无命中记录。</p>
        ) : (
          <div className="table-wrap-new">
            <table className="table-new">
              <thead>
                <tr>
                  <th>记忆 id</th>
                  <th>阶段</th>
                  <th>风险</th>
                  <th>分数</th>
                  <th>次数</th>
                  <th>最近时间</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {view.records.map((record) => (
                  <tr key={`${record.memory_id}-${record.stage}`}>
                    <td>
                      <code>{record.memory_id}</code>
                    </td>
                    <td>{record.stage === 'write' ? '写入' : '检索'}</td>
                    <td>
                      <Tag tone={record.risk === 'high' ? 'danger' : 'warning'}>
                        {record.risk === 'high' ? '高风险' : '中风险'}
                      </Tag>
                    </td>
                    <td>{record.score.toFixed(3)}</td>
                    <td>{record.hits}</td>
                    <td>{record.last_seen_at}</td>
                    <td>
                      <Button disabled={busy === record.memory_id} onClick={() => sendReview(record.memory_id)}>
                        {busy === record.memory_id ? '送审中…' : '送审'}
                      </Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </>
  )
}

export function DiagnosticsPage() {
  const { params, setQuery } = useRoute()
  const tab = readEnum(params, 'tab', VALUES, 'answer')
  return (
    <div className="page page-tabs">
      <Tabs
        items={VIEWS}
        value={tab}
        onChange={(next) => setQuery({ tab: next === 'answer' ? null : next })}
        ariaLabel="智能诊断视图"
      />
      {tab === 'answer' ? <AnswerPanel /> : null}
      {tab === 'gaps' ? <GapPanel /> : null}
      {tab === 'conflicts' ? <ConflictPanel /> : null}
      {tab === 'injections' ? <InjectionPanel /> : null}
    </div>
  )
}