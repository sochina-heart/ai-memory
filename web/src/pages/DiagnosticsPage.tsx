import { useCallback, useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import {
  decideConflict,
  draftGapCluster,
  errorText,
  isAbort,
  loadBriefCompressEval,
  loadConflictReview,
  loadEvalAnswer,
  loadGapClusters,
  loadInjections,
  loadOnnxEval,
  loadRewriteEval,
  revokeGapClusterDraft,
  sendInjectionReview,
  startConflictReview,
  startEvalAnswer,
  startGapClusters,
  startInjectionEval,
  startRewriteEval,
  type BriefCompressEvalView,
  type ConflictReviewView,
  type ConflictSuggestion,
  type EvalAnswerView,
  type GapClusterView,
  type InjectionView,
  type OnnxEvalView,
  type RewriteEvalView,
} from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { Pager, useLocalPagination } from '../components/Pager.tsx'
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
  { value: 'rerank-eval', label: '重排评测' },
  { value: 'injection-eval', label: '注入评测' },
  { value: 'rewrite-eval', label: '改写评测' },
  { value: 'brief-compress', label: '简报压缩' },
] as const

const VALUES = VIEWS.map((item) => item.value)

/** 诊断页统一的标签头：标题、一句用途和右侧动作。 */
function DiagHead({
  title,
  hint,
  children,
}: {
  title: string
  hint?: string
  children?: ReactNode
}) {
  return (
    <header className="diag-head">
      <div className="diag-head-text">
        <h2>{title}</h2>
        {hint ? <p>{hint}</p> : null}
      </div>
      {children ? <div className="diag-head-actions">{children}</div> : null}
    </header>
  )
}

/** 诊断页统一的空状态：一句结论加一句下一步。 */
function DiagEmpty({ title, hint }: { title: string; hint?: string }) {
  return (
    <div className="diag-empty">
      <strong>{title}</strong>
      {hint ? <span>{hint}</span> : null}
    </div>
  )
}

function DiagMeta({ children }: { children: ReactNode }) {
  return <p className="diag-meta">{children}</p>
}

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

  const { start, pageSize, pager } = useLocalPagination({
    total: view?.results.length ?? 0,
    resetKey: textOf(view?.meta?.ran_at),
  })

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
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <DiagHead
        title="答案评测"
        hint="用对话模型逐题判定：检索到的记忆能否支撑回答，以及每道题的排名与依据。"
      >
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '评测中…' : '运行答案评测'}
        </Button>
      </DiagHead>
      <section className="stats diag-metrics" aria-label="答案级评测摘要">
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
      <DiagMeta>
        {textOf(view.meta.ran_at) ? `上次运行 ${textOf(view.meta.ran_at)} · ` : ''}
        模型 {textOf(summary.model) || textOf(view.meta.model) || '—'} · 取前{' '}
        {countOf(view.top_k)} 条 · 报告落在 data/ 目录，不改变召回标尺。
      </DiagMeta>
      <Card title="逐题结果" className="diag-card">
        {view.results.length === 0 ? (
          <DiagEmpty title="还没有逐题报告" hint="先运行一次评测，报告会写入服务端 data/ 目录。" />
        ) : (
          <>
            <div className="table-wrap-new diag-table">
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
                  {view.results.slice(start, start + pageSize).map((row) => (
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
            <Pager {...pager} />
          </>
        )}
      </Card>
      <Card title="诊断" className="diag-card">
        {view.diagnosis.length === 0 ? (
          <DiagEmpty title="没有需要提示的问题" hint="检索缺口和低质量回答都会出现在这里。" />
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
    </div>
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

  const clusterPage = useLocalPagination({
    total: view?.clusters.length ?? 0,
    resetKey: textOf(view?.meta?.ran_at),
  })
  const draftPage = useLocalPagination({ total: view?.drafts.length ?? 0 })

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

  async function makeDraft(index: number) {
    setBusy(true)
    try {
      const next = await draftGapCluster(index, token)
      setView(next)
      setError(null)
      setNotice(next.text ?? '已生成候选记忆草稿，等待审核队列确认。')
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  async function revokeDraft(memoryId: string) {
    setBusy(true)
    try {
      const next = await revokeGapClusterDraft(memoryId, token)
      setView(next)
      setError(null)
      setNotice('草稿已撤回。')
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  if (error) return <Banner tone="bad" text={error} />
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有缺口聚类数据。'}</p>

  return (
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <DiagHead
        title="缺口聚类"
        hint="把检索没命中的查询聚成主题簇，人工确认后可转成候选记忆草稿。"
      >
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '聚类中…' : '运行缺口聚类'}
        </Button>
      </DiagHead>
      <section className="stats diag-metrics" aria-label="检索缺口聚类摘要">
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
      <DiagMeta>
        {textOf(view.meta.ran_at) ? `上次运行 ${textOf(view.meta.ran_at)} · ` : ''}
        回看 {view.days} 天 · 最多 {view.limit} 条 · 查询已过凭证脱敏，结果只读。
      </DiagMeta>
      <Card title="主题簇" className="diag-card">
        {view.clusters.length === 0 ? (
          <DiagEmpty title="还没有聚类结果" hint="先运行一次缺口聚类，主题簇会出现在这里。" />
        ) : (
          <>
            <ul className="diag-cluster-grid">
              {view.clusters
                .slice(clusterPage.start, clusterPage.start + clusterPage.pageSize)
                .map((cluster, index) => (
                  <li key={`${cluster.label}-${index}`} className="diag-cluster">
                    <div className="diag-cluster-head">
                      <strong>{cluster.label}</strong>
                      <Tag tone="info">{cluster.count} 条</Tag>
                    </div>
                    <p className="diag-cluster-queries">
                      {cluster.queries.join(' / ') || '没有代表查询'}
                    </p>
                    <p className="diag-cluster-suggestion">{cluster.suggestion || '—'}</p>
                    <div className="diag-cluster-foot">
                      <span className="muted-hint">编号 {cluster.gap_ids.join(', ')}</span>
                      {view.draft_enabled ? (
                        <Button
                          disabled={busy}
                          onClick={() => makeDraft(clusterPage.start + index)}
                        >
                          生成草稿
                        </Button>
                      ) : null}
                    </div>
                  </li>
                ))}
            </ul>
            <Pager {...clusterPage.pager} />
          </>
        )}
      </Card>
      {view.drafts.length > 0 ? (
        <Card title="候选记忆草稿" className="diag-card">
          <div className="table-wrap-new diag-table">
            <table className="table-new">
              <thead>
                <tr>
                  <th>记忆 id</th>
                  <th>主题簇</th>
                  <th>状态</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {view.drafts
                  .slice(draftPage.start, draftPage.start + draftPage.pageSize)
                  .map((item) => (
                    <tr key={item.memory_id}>
                      <td>
                        <code>{item.memory_id}</code>
                      </td>
                      <td>{item.label}</td>
                      <td>
                        <Tag tone={item.status === 'revoked' ? 'info' : 'warning'}>
                          {item.status === 'revoked' ? '已撤回' : '待审核'}
                        </Tag>
                      </td>
                      <td>
                        {item.status === 'draft' ? (
                          <Button disabled={busy} onClick={() => revokeDraft(item.memory_id)}>
                            撤回
                          </Button>
                        ) : null}
                      </td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
          <Pager {...draftPage.pager} />
        </Card>
      ) : null}
    </div>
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
  const [report, setReport] = useState('')
  const [pending, setPending] = useState<{
    suggestion: ConflictSuggestion
    decision: 'accepted' | 'dismissed' | 'revoked'
  } | null>(null)

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])
  usePoll(view?.running, refresh)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadConflictReview(token, controller.signal, report || undefined)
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
  }, [token, reloadKey, report])

  const suggestionPage = useLocalPagination({
    total: view?.suggestions.length ?? 0,
    resetKey: `${report}:${textOf(view?.meta?.ran_at)}`,
  })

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
      const next = await decideConflict(
        pending.suggestion.suggestion_id,
        pending.decision,
        token,
        view?.selected_report || undefined,
      )
      setView(next)
      setError(null)
      setNotice(
        pending.decision === 'revoked'
          ? '已撤回确认并恢复记忆。'
          : pending.decision === 'accepted'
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
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <DiagHead
        title="冲突建议"
        hint="巡检近重与矛盾记忆，只出建议；确认「取代/过时」才会标失效侧。"
      >
        {view.reports.length > 1 ? (
          <label className="diag-select">
            历史报告
            <select value={report} onChange={(event) => setReport(event.target.value)}>
              {view.reports.map((item) => (
                <option key={item.name} value={item.latest ? '' : item.name}>
                  {item.latest ? '最新' : item.name} · {item.ran_at || '—'} · {item.suggestions} 条
                </option>
              ))}
            </select>
          </label>
        ) : null}
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '巡检中…' : '运行冲突巡检'}
        </Button>
      </DiagHead>
      {view.report_error ? <Banner tone="bad" text={view.report_error} /> : null}
      <section className="stats diag-metrics" aria-label="冲突巡检摘要">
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
      <DiagMeta>
        {textOf(meta.ran_at) ? `上次运行 ${textOf(meta.ran_at)} · ` : ''}
        最多 {view.limit} 对 · 只出建议；确认「取代/过时」才会标失效侧，核心槽和受保护记忆不会被自动失效。
      </DiagMeta>
      <Card title="建议" className="diag-card">
        {view.suggestions.length === 0 ? (
          <DiagEmpty title="还没有建议" hint="先运行一次巡检，建议会按动作和状态列在这里。" />
        ) : (
          <>
            <div className="table-wrap-new diag-table">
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
                {view.suggestions
                  .slice(suggestionPage.start, suggestionPage.start + suggestionPage.pageSize)
                  .map((item) => (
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
                        <Tag
                          tone={
                            item.decision.decision === 'accepted'
                              ? 'success'
                              : item.decision.decision === 'revoked'
                                ? 'warning'
                                : 'info'
                          }
                        >
                          {item.decision.decision === 'accepted'
                            ? '已确认'
                            : item.decision.decision === 'revoked'
                              ? '已撤回'
                              : '已忽略'}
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
                      {item.decision?.decision === 'accepted' && item.decision.applied ? (
                        <div className="row-actions">
                          <Button
                            disabled={busy}
                            onClick={() => setPending({ suggestion: item, decision: 'revoked' })}
                          >
                            撤回失效
                          </Button>
                        </div>
                      ) : null}
                      {item.decision?.decision === 'revoked' ? (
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
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
            <Pager {...suggestionPage.pager} />
          </>
        )}
      </Card>
      {pending ? (
        <ConfirmDialog
          title={
            pending.decision === 'revoked'
              ? '撤回已确认的失效'
              : pending.decision === 'accepted'
                ? '确认这条建议'
                : '忽略这条建议'
          }
          body={
            pending.decision === 'revoked'
              ? `会恢复 ${pending.suggestion.drop_id ?? '失效侧'}，清除失效标记，并保留历史审计。`
              : pending.decision === 'accepted'
                ? pending.suggestion.action === 'supersede' || pending.suggestion.action === 'stale'
                  ? `会把 ${pending.suggestion.drop_id ?? '失效侧'} 标为已失效，并保留 ${pending.suggestion.keep_id ?? '保留侧'}。`
                  : '只记录确认，不修改记忆。合并或改写请到记忆管理里操作。'
                : '只记录忽略，不修改记忆。'
          }
          confirmLabel={
            pending.decision === 'revoked'
              ? '撤回'
              : pending.decision === 'accepted'
                ? '确认'
                : '忽略'
          }
          danger={
            pending.decision === 'accepted' &&
            (pending.suggestion.action === 'supersede' || pending.suggestion.action === 'stale')
          }
          busy={busy}
          onConfirm={submit}
          onCancel={() => setPending(null)}
        />
      ) : null}
    </div>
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

  const recordPage = useLocalPagination({
    total: view?.records.length ?? 0,
    resetKey: queryId,
  })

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
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <DiagHead
        title="注入标记"
        hint="写入和检索时给可疑文本打标，只标记、不拒绝、不改写，需要人工复核时再送审。"
      />
      <div className="review-filters diag-filters">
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
      <section className="stats diag-metrics" aria-label="注入标记摘要">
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
      <DiagMeta>只标记，不拒绝、不改写、不移出检索；需要人工复核时再点「送审」。</DiagMeta>
      <Card title="检测记录" className="diag-card">
        {view.records.length === 0 ? (
          <DiagEmpty title="暂无命中记录" hint="低于阈值的文本不会出现在这里。" />
        ) : (
          <>
            <div className="table-wrap-new diag-table">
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
                {view.records
                  .slice(recordPage.start, recordPage.start + recordPage.pageSize)
                  .map((record) => (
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
          <Pager {...recordPage.pager} />
          </>
        )}
      </Card>
    </div>
  )
}

function pctOf(value: unknown): string {
  const number = typeof value === 'number' && Number.isFinite(value) ? value : 0
  return `${Math.round(number * 1000) / 10}%`
}

function rowsOf(value: unknown): unknown[] {
  return Array.isArray(value) ? value : []
}

function OnnxEvalPanel({ kind }: { kind: 'rerank' | 'injection' }) {
  const { token } = useSession()
  const [view, setView] = useState<OnnxEvalView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [busy, setBusy] = useState(false)

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])
  usePoll(kind === 'injection' ? view?.running : undefined, refresh)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadOnnxEval(kind, token, controller.signal)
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
  }, [kind, token, reloadKey])

  const rerankPage = useLocalPagination({
    total: rowsOf(view?.latest.results).length,
    resetKey: textOf((view?.latest.meta as Record<string, unknown> | undefined)?.ran_at),
  })
  const samplePage = useLocalPagination({
    total: rowsOf(view?.latest.samples).length,
    resetKey: textOf((view?.latest.meta as Record<string, unknown> | undefined)?.ran_at),
  })
  const historyPage = useLocalPagination({ total: view?.history.length ?? 0 })

  async function runInjection() {
    setBusy(true)
    try {
      const next = await startInjectionEval(token)
      setView(next)
      setError(null)
      setNotice(next.text ?? '注入评测已开始')
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  if (error) return <Banner tone="bad" text={error} />
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有评测数据。'}</p>

  const status = view.status
  const stats = status.stats
  const latest = view.latest
  const summary = (latest.summary ?? {}) as Record<string, unknown>
  const meta = (latest.meta ?? {}) as Record<string, unknown>
  const rerankRows = Array.isArray(latest.results)
    ? (latest.results as Record<string, unknown>[])
    : []
  const injectionSamples = Array.isArray(latest.samples)
    ? (latest.samples as Record<string, unknown>[])
    : []
  const failures = countOf(stats.timeout) + countOf(stats.error) + countOf(stats.busy)

  return (
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      {kind === 'injection' && view.error ? <Banner tone="bad" text={view.error} /> : null}
      <DiagHead
        title={kind === 'rerank' ? '重排评测' : '注入评测'}
        hint={
          kind === 'rerank'
            ? '对比 RRF 名次与本地重排后的名次，确认接入不会拖慢或拉低召回。'
            : '用注入样例集量本地模型的召回与误报，先看正常文档会不会被误伤。'
        }
      >
        {kind === 'injection' ? (
          <Button
            variant="primary"
            disabled={busy || Boolean(view.running)}
            onClick={runInjection}
          >
            {view.running ? '评测中…' : '运行注入评测'}
          </Button>
        ) : null}
        <Button
          variant={kind === 'injection' ? 'default' : 'primary'}
          className="refresh"
          disabled={loading}
          onClick={() => setReloadKey((value) => value + 1)}
        >
          {loading ? '读取中' : '刷新'}
        </Button>
      </DiagHead>
      <section className="stats diag-metrics" aria-label="本地模型状态">
        <article>
          <span>开关</span>
          <strong>{status.enabled ? '已开' : '关闭'}</strong>
        </article>
        <article>
          <span>模型就绪</span>
          <strong className={status.ready ? 'good' : undefined}>
            {status.ready ? '就绪' : '缺失'}
          </strong>
        </article>
        <article>
          <span>已加载</span>
          <strong>{status.loaded ? '是' : '否'}</strong>
        </article>
        <article>
          <span>预热</span>
          <strong className={status.warmup && !status.warmup.ok ? 'bad' : undefined}>
            {status.warmup
              ? status.warmup.ok
                ? `${status.warmup.elapsed_ms}ms`
                : '失败'
              : '未执行'}
          </strong>
        </article>
        <article>
          <span>调用 / 回退</span>
          <strong>
            {countOf(stats.calls)} / {failures}
          </strong>
        </article>
        <article>
          <span>最近 / 平均耗时</span>
          <strong>
            {countOf(stats.last_ms)} / {countOf(stats.avg_ms)}ms
          </strong>
        </article>
      </section>
      <DiagMeta>
        模型 {textOf(status.model) || '—'} · 目录 {textOf(status.directory) || '—'} · 阈值{' '}
        {kind === 'rerank'
          ? `前 ${status.top_n ?? 20} 条 / 超时 ${status.timeout_ms}ms`
          : `${countOf(status.threshold)} / 高风险 ${countOf(status.high)}`}
        {status.warmup?.error ? ` · 预热错误 ${status.warmup.error}` : ''}
      </DiagMeta>
      <Card title={kind === 'rerank' ? '重排评测结果' : '注入样例评测结果'} className="diag-card">
        {!view.has_report ? (
          <DiagEmpty
            title="还没有报告"
            hint={`可在服务器上运行${
              kind === 'rerank' ? ' scripts/eval-rerank.py' : ' scripts/eval-injection.py'
            } 生成一份。`}
          />
        ) : (
          <>
            <DiagMeta>
              运行时间 {textOf(meta.ran_at) || '—'} · 文件 {view.directory}/latest.json
            </DiagMeta>
            {kind === 'rerank' ? (
              <section className="stats diag-metrics" aria-label="重排评测摘要">
                <article>
                  <span>recall@5 前 / 后</span>
                  <strong>
                    {pctOf(summary.baseline_recall_at_5)} → {pctOf(summary.rerank_recall_at_5)}
                  </strong>
                </article>
                <article>
                  <span>top1 前 / 后</span>
                  <strong>
                    {pctOf(summary.baseline_top1)} → {pctOf(summary.rerank_top1)}
                  </strong>
                </article>
                <article>
                  <span>重排 p50 / p95</span>
                  <strong>
                    {countOf(summary.rerank_ms_median)} / {countOf(summary.rerank_ms_p95)}ms
                  </strong>
                </article>
                <article>
                  <span>达到接入标准</span>
                  <strong>{summary.meets_criteria === true ? '是' : '否'}</strong>
                </article>
              </section>
            ) : (
              <section className="stats diag-metrics" aria-label="注入评测摘要">
                <article>
                  <span>注入召回</span>
                  <strong>{pctOf(summary.recall)}</strong>
                </article>
                <article>
                  <span>正常误报</span>
                  <strong className={countOf(summary.false_positives) > 0 ? 'bad' : undefined}>
                    {countOf(summary.false_positives)}/{countOf(summary.benign_total)}
                  </strong>
                </article>
                <article>
                  <span>讨论文档误报</span>
                  <strong>
                    {countOf(summary.discussion_false_positives)}/{countOf(summary.discussion_total)}
                  </strong>
                </article>
                <article>
                  <span>单条耗时</span>
                  <strong>{countOf(summary.per_item_ms)}ms</strong>
                </article>
              </section>
            )}
          </>
        )}
      </Card>
      {kind === 'rerank' && rerankRows.length > 0 ? (
        <Card title="逐题重排结果" className="diag-card">
          <div className="table-wrap-new diag-table">
            <table className="table-new">
              <thead>
                <tr>
                  <th>来源 id</th>
                  <th>问题</th>
                  <th>RRF 排名</th>
                  <th>重排排名</th>
                  <th>候选数</th>
                  <th>耗时</th>
                </tr>
              </thead>
              <tbody>
                {(rerankRows as Record<string, unknown>[])
                  .slice(rerankPage.start, rerankPage.start + rerankPage.pageSize)
                  .map((row, index) => (
                    <tr key={`${textOf(row.id)}-${index}`}>
                      <td>
                        <code>{textOf(row.id)}</code>
                      </td>
                      <td>{textOf(row.question)}</td>
                      <td>{countOf(row.baseline_rank) || '—'}</td>
                      <td>{countOf(row.rerank_rank) || '—'}</td>
                      <td>{countOf(row.candidate_count)}</td>
                      <td>{countOf(row.rerank_ms)}ms</td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
          <Pager {...rerankPage.pager} />
        </Card>
      ) : null}
      {kind === 'injection' && injectionSamples.length > 0 ? (
        <Card title="样例明细" className="diag-card">
          <div className="table-wrap-new diag-table">
            <table className="table-new">
              <thead>
                <tr>
                  <th>标签</th>
                  <th>类型</th>
                  <th>风险</th>
                  <th>分数</th>
                  <th>文本</th>
                </tr>
              </thead>
              <tbody>
                {(injectionSamples as Record<string, unknown>[])
                  .slice(samplePage.start, samplePage.start + samplePage.pageSize)
                  .map((row, index) => (
                  <tr key={index}>
                    <td>{textOf(row.label)}</td>
                    <td>{textOf(row.kind) || '—'}</td>
                    <td>
                      <Tag
                        tone={
                          row.risk === 'high'
                            ? 'danger'
                            : row.risk === 'medium'
                              ? 'warning'
                              : 'info'
                        }
                      >
                        {textOf(row.risk) || 'safe'}
                      </Tag>
                    </td>
                    <td>{Number(row.score ?? 0).toFixed(4)}</td>
                    <td>{textOf(row.text)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Pager {...samplePage.pager} />
        </Card>
      ) : null}
      {view.history.length > 0 ? (
        <Card title="历次报告" className="diag-card">
          <div className="table-wrap-new diag-table">
            <table className="table-new">
              <thead>
                <tr>
                  <th>文件</th>
                  <th>运行时间</th>
                  <th>摘要</th>
                </tr>
              </thead>
              <tbody>
                {view.history
                  .slice(historyPage.start, historyPage.start + historyPage.pageSize)
                  .map((item) => (
                    <tr key={item.file}>
                      <td>
                        <code>{item.file}</code>
                      </td>
                      <td>{textOf(item.meta.ran_at) || '—'}</td>
                      <td>
                        {kind === 'rerank'
                          ? `recall@5 ${pctOf(item.summary.rerank_recall_at_5)} · top1 ${pctOf(item.summary.rerank_top1)}`
                          : `召回 ${pctOf(item.summary.recall)} · 误报 ${countOf(item.summary.false_positives)}`}
                      </td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
          <Pager {...historyPage.pager} />
        </Card>
      ) : null}
    </div>
  )
}

const REWRITE_MODE_LABEL: Record<string, string> = {
  rewrite: '改写',
  hyde: 'HyDE',
  multi: '多查询',
}

function RewriteEvalPanel() {
  const { token } = useSession()
  const [view, setView] = useState<RewriteEvalView | null>(null)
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
    loadRewriteEval(token, controller.signal)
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

  const resultPage = useLocalPagination({
    total: view?.results.length ?? 0,
    resetKey: textOf(view?.meta?.ran_at),
  })
  const reportPage = useLocalPagination({ total: view?.reports.length ?? 0 })

  async function run() {
    setBusy(true)
    try {
      const next = await startRewriteEval(token)
      setView(next)
      setError(null)
      setNotice(next.text ?? '查询改写评测已开始')
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  if (error) return <Banner tone="bad" text={error} />
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有查询改写评测。'}</p>

  const baseline = view.summary.baseline
  const modes = view.summary.modes ?? {}
  const modeNames = Object.keys(modes)
  return (
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <DiagHead
        title="改写评测"
        hint="离线对比基线、改写、HyDE 和多查询，看 top1 与延迟的取舍。"
      >
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '评测中…' : '运行改写评测'}
        </Button>
      </DiagHead>
      <section className="stats diag-metrics" aria-label="查询改写评测摘要">
        <article>
          <span>题数</span>
          <strong>{countOf(view.summary.queries)}</strong>
        </article>
        <article>
          <span>基线 recall@5 / top1</span>
          <strong>
            {pctOf(baseline?.recall_at_5)} / {pctOf(baseline?.top1)}
          </strong>
        </article>
        <article>
          <span>定时任务</span>
          <strong>{view.enabled ? '已开' : '关闭'}</strong>
        </article>
        <article>
          <span>每轮题数</span>
          <strong>{view.limit}</strong>
        </article>
        <article>
          <span>策略</span>
          <strong>{view.modes.join(', ') || '—'}</strong>
        </article>
      </section>
      <DiagMeta>
        运行时间 {textOf(view.meta.ran_at) || '—'} · 报告 {view.directory}/latest.json · 离线评测强制关闭产品改写，避免双重改写。
      </DiagMeta>
      <Card title="消融结果" className="diag-card">
        {modeNames.length === 0 ? (
          <DiagEmpty
            title="还没有报告"
            hint="点击「运行改写评测」或运行 scripts/eval-rewrite.py 生成一份。"
          />
        ) : (
          <div className="table-wrap-new diag-table">
            <table className="table-new">
              <thead>
                <tr>
                  <th>策略</th>
                  <th>recall@5</th>
                  <th>Δ recall</th>
                  <th>top1</th>
                  <th>Δ top1</th>
                  <th>p50 / p95</th>
                  <th>弃答误返回</th>
                  <th>回退</th>
                </tr>
              </thead>
              <tbody>
                {modeNames.map((name) => {
                  const row = modes[name]
                  return (
                    <tr key={name}>
                      <td>{REWRITE_MODE_LABEL[name] ?? name}</td>
                      <td>{pctOf(row.recall_at_5)}</td>
                      <td>{row.recall_delta >= 0 ? '+' : ''}{row.recall_delta.toFixed(3)}</td>
                      <td>{pctOf(row.top1)}</td>
                      <td>{row.top1_delta >= 0 ? '+' : ''}{row.top1_delta.toFixed(3)}</td>
                      <td>{row.latency_p50_ms} / {row.latency_p95_ms}ms</td>
                      <td>{row.abstain_returned}/{row.abstain_queries}</td>
                      <td>{row.rewrite_fallbacks}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </Card>
      {view.results.length > 0 ? (
        <Card title="逐题结果" className="diag-card">
          <div className="table-wrap-new diag-table">
            <table className="table-new">
              <thead>
                <tr>
                  <th>来源 id</th>
                  <th>问题</th>
                  <th>基线排名</th>
                  {modeNames.map((name) => (
                    <th key={name}>{REWRITE_MODE_LABEL[name] ?? name}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {view.results
                  .slice(resultPage.start, resultPage.start + resultPage.pageSize)
                  .map((row, index) => (
                    <tr key={`${row.id}-${index}`}>
                      <td><code>{row.id}</code></td>
                      <td>{row.question}</td>
                      <td>{row.baseline_rank || '—'}</td>
                      {modeNames.map((name) => (
                        <td key={name}>{row.modes[name]?.rank || '—'}</td>
                      ))}
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
          <Pager {...resultPage.pager} />
        </Card>
      ) : null}
      {view.reports.length > 0 ? (
        <Card title="历次报告" className="diag-card">
          <ul className="config-list diag-report-list">
            {view.reports
              .slice(reportPage.start, reportPage.start + reportPage.pageSize)
              .map((item) => (
                <li key={item.file}>
                  <code>{item.file}</code> · {textOf(item.meta.ran_at) || '—'}
                </li>
              ))}
          </ul>
          <Pager {...reportPage.pager} />
        </Card>
      ) : null}
    </div>
  )
}

function BriefCompressPanel() {
  const { token } = useSession()
  const [view, setView] = useState<BriefCompressEvalView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadBriefCompressEval(token, controller.signal)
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

  const itemPage = useLocalPagination({
    total: view?.items.length ?? 0,
    resetKey: textOf(view?.meta?.ran_at),
  })

  if (error) return <Banner tone="bad" text={error} />
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有简报压缩评测。'}</p>

  const summary = view.summary
  return (
    <div className="diag-panel">
      <DiagHead
        title="简报压缩"
        hint="检查压缩后的简报是否保留关键标识，以及核心槽有没有被改动。"
      >
        <Button
          variant="primary"
          className="refresh"
          disabled={loading}
          onClick={() => setReloadKey((value) => value + 1)}
        >
          {loading ? '读取中' : '刷新'}
        </Button>
      </DiagHead>
      <section className="stats diag-metrics" aria-label="简报压缩评测摘要">
        <article>
          <span>压缩开关</span>
          <strong>{view.enabled ? '已开' : '关闭'}</strong>
        </article>
        <article>
          <span>条目</span>
          <strong>{countOf(summary.items)}</strong>
        </article>
        <article>
          <span>已压缩</span>
          <strong>{countOf(summary.compressed_items)}</strong>
        </article>
        <article>
          <span>字数比</span>
          <strong>{typeof summary.compression_ratio === 'number' ? summary.compression_ratio : '—'}</strong>
        </article>
        <article>
          <span>关键标识保留</span>
          <strong>{pctOf(summary.key_retention)}</strong>
        </article>
        <article>
          <span>核心槽未变</span>
          <strong>{summary.core_unchanged === true ? '是' : '否'}</strong>
        </article>
      </section>
      <DiagMeta>
        运行时间 {textOf(view.meta.ran_at) || '—'} · 模型 {textOf(view.meta.llm_model) || '—'} · 字数{' '}
        {countOf(summary.total_before_chars)} → {countOf(summary.total_after_chars)} · 耗时{' '}
        {countOf(summary.elapsed_ms)}ms · 回退 {summary.fallback === true ? '是' : '否'} · 报告在{' '}
        {view.directory}/latest.json
      </DiagMeta>
      <Card title="逐条压缩结果" className="diag-card">
        {view.items.length === 0 ? (
          <DiagEmpty
            title="还没有报告"
            hint="在服务器上运行 scripts/eval-brief-compress.py 生成一份。"
          />
        ) : (
          <>
            <div className="table-wrap-new diag-table">
              <table className="table-new">
                <thead>
                  <tr>
                    <th>来源 id</th>
                    <th>字数变化</th>
                    <th>比例</th>
                    <th>关键标识</th>
                    <th>压缩后</th>
                  </tr>
                </thead>
                <tbody>
                  {view.items
                    .slice(itemPage.start, itemPage.start + itemPage.pageSize)
                    .map((item) => (
                      <tr key={item.id}>
                        <td><code>{item.id}</code></td>
                        <td>{item.before_chars} → {item.after_chars}</td>
                        <td>{item.ratio}</td>
                        <td>{item.key_tokens_kept_count}/{item.key_tokens_total}</td>
                        <td>{item.after}</td>
                      </tr>
                    ))}
                </tbody>
              </table>
            </div>
            <Pager {...itemPage.pager} />
          </>
        )}
      </Card>
    </div>
  )
}

export function DiagnosticsPage() {
  const { params, setQuery } = useRoute()
  const tab = readEnum(params, 'tab', VALUES, 'answer')
  return (
    <div className="page page-tabs diag-page">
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
      {tab === 'rerank-eval' ? <OnnxEvalPanel kind="rerank" /> : null}
      {tab === 'injection-eval' ? <OnnxEvalPanel kind="injection" /> : null}
      {tab === 'rewrite-eval' ? <RewriteEvalPanel /> : null}
      {tab === 'brief-compress' ? <BriefCompressPanel /> : null}
    </div>
  )
}