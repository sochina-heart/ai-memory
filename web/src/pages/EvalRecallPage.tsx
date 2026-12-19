import { useCallback, useEffect, useRef, useState } from 'react'
import {
  errorText,
  isAbort,
  loadEvalQuestions,
  loadEvalRecall,
  loadEvalRuns,
  saveEvalRecall,
  startEvalRecall,
  type EvalQuestionRecord,
  type EvalRecallView,
  type EvalRunRecord,
} from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { HoverText } from '../components/HoverText.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Card } from '../components/ui/Card.tsx'
import { Modal } from '../components/ui/Modal.tsx'
import { Tag } from '../components/ui/Tag.tsx'
import { useSession } from '../session.tsx'

const POLL_MS = 4_000

function score(value: number | undefined): string {
  return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(3) : '—'
}

function whole(value: number | undefined): string {
  return typeof value === 'number' && Number.isFinite(value) ? String(value) : '—'
}

function stampText(value: string | undefined): string {
  if (!value) return '—'
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return value
  const month = String(parsed.getMonth() + 1).padStart(2, '0')
  const day = String(parsed.getDate()).padStart(2, '0')
  const clock = `${String(parsed.getHours()).padStart(2, '0')}:${String(parsed.getMinutes()).padStart(2, '0')}`
  return `${month}-${day} ${clock}`
}

function trendRuns(rows: EvalRunRecord[]): EvalRunRecord[] {
  const newest = rows[0]
  if (!newest) return []
  const setId = newest.question_set_id
  return rows
    .filter((row) => row.question_set_id === setId)
    .slice()
    .reverse()
}

function linePoints(
  rows: EvalRunRecord[],
  key: 'recall_at_5' | 'top1',
  width: number,
  height: number,
  pad: number,
): string {
  const innerW = width - pad * 2
  const innerH = height - pad * 2
  return rows
    .map((row, index) => {
      const value = row[key]
      const x = pad + (rows.length === 1 ? innerW / 2 : (index / (rows.length - 1)) * innerW)
      const y = pad + (1 - (typeof value === 'number' ? Math.min(1, Math.max(0, value)) : 0)) * innerH
      return `${x.toFixed(1)},${y.toFixed(1)}`
    })
    .join(' ')
}

function EvalTrend({ rows }: { rows: EvalRunRecord[] }) {
  const series = trendRuns(rows)
  const width = 640
  const height = 168
  const pad = 28
  const model = series.at(-1)?.embed_model
  if (series.length < 2) {
    return (
      <p className="empty">
        同一套题至少跑完两次，才会画出 recall@5 和 top1 的走势。换题之后从新的一套重新计。
      </p>
    )
  }
  return (
    <div className="eval-trend">
      <svg viewBox={`0 0 ${width} ${height}`} role="img" aria-label="同一套题的 recall@5 和 top1 走势">
        <line
          className="eval-trend-axis"
          x1={pad}
          y1={pad}
          x2={pad}
          y2={height - pad}
        />
        <line
          className="eval-trend-axis"
          x1={pad}
          y1={height - pad}
          x2={width - pad}
          y2={height - pad}
        />
        <text className="eval-trend-tick" x={4} y={pad + 4}>
          1
        </text>
        <text className="eval-trend-tick" x={4} y={height - pad + 4}>
          0
        </text>
        <polyline className="eval-trend-recall" fill="none" points={linePoints(series, 'recall_at_5', width, height, pad)} />
        <polyline className="eval-trend-top1" fill="none" points={linePoints(series, 'top1', width, height, pad)} />
      </svg>
      <p className="eval-trend-legend">
        <span className="eval-trend-recall-key">recall@5</span>
        <span className="eval-trend-top1-key">top1</span>
        <span>
          题面 {series[0]?.question_set_id ?? '—'} · {series.length} 次
          {model ? ` · ${model}` : ''}
        </span>
      </p>
    </div>
  )
}

export function EvalRecallPage() {
  const { token } = useSession()
  const [view, setView] = useState<EvalRecallView | null>(null)
  const [interval, setInterval] = useState('')
  const [questions, setQuestions] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [drawer, setDrawer] = useState<'questions' | 'runs' | null>(null)
  const [questionRows, setQuestionRows] = useState<EvalQuestionRecord[]>([])
  const [runRows, setRunRows] = useState<EvalRunRecord[]>([])
  const [recordError, setRecordError] = useState<string | null>(null)
  const dirty = useRef(false)

  const apply = useCallback((next: EvalRecallView, syncForm: boolean) => {
    setView(next)
    if (syncForm) {
      dirty.current = false
      setInterval(String(next.interval))
      setQuestions(String(next.questions_limit))
    }
    setError(null)
  }, [])

  const refreshRuns = useCallback(() => {
    loadEvalRuns(token)
      .then((payload) => setRunRows(payload.records))
      .catch((reason: unknown) => setError(errorText(reason)))
  }, [token])

  const refresh = useCallback(() => {
    loadEvalRecall(token)
      .then((next) => apply(next, !dirty.current))
      .catch((reason: unknown) => setError(errorText(reason)))
    refreshRuns()
  }, [apply, refreshRuns, token])

  useEffect(() => {
    const controller = new AbortController()
    loadEvalRecall(token, controller.signal)
      .then((next) => apply(next, true))
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setError(errorText(reason))
      })
    refreshRuns()
    return () => controller.abort()
  }, [apply, refreshRuns, token])

  useEffect(() => {
    const timer = window.setInterval(refresh, POLL_MS)
    return () => window.clearInterval(timer)
  }, [refresh])

  function note(next: EvalRecallView, fallback: string) {
    apply(next, true)
    if (next.apply_error) setNotice(next.apply_error)
    else if (next.restart_required) setNotice('已保存，这一项要重启服务才生效。')
    else setNotice(next.text || fallback)
  }

  async function onToggle(enabled: boolean) {
    setBusy(true)
    try {
      note(await saveEvalRecall({ eval_recall: enabled }, token), enabled ? '定时测评已打开。' : '定时测评已关闭。')
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  async function onSave() {
    const seconds = Number(interval)
    const count = Number(questions)
    if (!Number.isInteger(seconds) || !Number.isInteger(count)) {
      setError('间隔和题数要是整数。')
      return
    }
    setBusy(true)
    try {
      note(
        await saveEvalRecall(
          { eval_recall_interval: seconds, eval_recall_questions: count },
          token,
        ),
        '已保存，下一轮生效。',
      )
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  function openRecords(kind: 'questions' | 'runs') {
    setDrawer(kind)
    setRecordError(null)
    const done = (reason: unknown) => setRecordError(errorText(reason))
    if (kind === 'questions') {
      loadEvalQuestions(token)
        .then((payload) => setQuestionRows(payload.records))
        .catch(done)
      return
    }
    loadEvalRuns(token)
      .then((payload) => setRunRows(payload.records))
      .catch(done)
  }

  async function onStart(action: 'run' | 'generate') {
    setBusy(true)
    try {
      note(await startEvalRecall(action, token), action === 'generate' ? '造题已开始。' : '测评已开始。')
    } catch (reason) {
      setError(errorText(reason))
      refresh()
    } finally {
      setBusy(false)
    }
  }

  const running = view?.running === true
  const ready = (view?.questions?.count ?? 0) > 0
  const report = view?.report
  const feedback = view?.feedback
  const feedbackReport = feedback?.report

  return (
    <div className="page wide">
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}

      <section className="config-block">
        <header className="overview-head">
          <h2>召回测评</h2>
          <div className="maint-history-tools">
            <Button className="refresh" disabled={busy} onClick={refresh}>
              刷新
            </Button>
          </div>
        </header>
        <p className="muted-hint">
          定时只重跑已经造好的题面，不调对话模型。打开后，到了间隔就跑；还没有跑过时，打开即算到点。造题用模型页勾选的「测评造题」，没有勾选就用默认语言模型。题面留在服务器的
          data/eval-questions.json，不进仓库。每次造题另存 data/questions/编号.json，路径记在库里。
        </p>
        <div className="schedule-switch eval-toolbar">
          <label className="switch">
            <input
              type="checkbox"
              checked={view?.enabled === true}
              disabled={busy || !view}
              onChange={(event) => void onToggle(event.target.checked)}
            />
            <span className="switch-track" aria-hidden="true">
              <span className="switch-thumb" />
            </span>
          </label>
          <Tag tone={view?.enabled ? 'success' : 'info'}>{view?.enabled ? '定时开' : '定时关'}</Tag>
          {running ? (
            <Tag tone="warning">{view?.phase === 'generate' ? '正在造题' : '正在测评'}</Tag>
          ) : null}
        </div>
        <form
          className="model-form-body model-form-body--two-col"
          onSubmit={(event) => {
            event.preventDefault()
            void onSave()
          }}
        >
          <label>
            间隔秒数
            <input
              inputMode="numeric"
              value={interval}
              disabled={busy || !view}
              onChange={(event) => {
                dirty.current = true
                setInterval(event.target.value)
              }}
            />
            <span className="muted-hint">范围 3600 到 31622400，默认 86400</span>
          </label>
          <label>
            造题条数
            <input
              inputMode="numeric"
              value={questions}
              disabled={busy || !view}
              onChange={(event) => {
                dirty.current = true
                setQuestions(event.target.value)
              }}
            />
            <span className="muted-hint">范围 20 到 400，默认 200。只在下次造题时用</span>
          </label>
          <div className="span-2 row-actions">
            <Button variant="primary" type="submit" disabled={busy || !view}>
              保存
            </Button>
            <Button disabled={busy || !view || running} onClick={() => void onStart('generate')}>
              造题
            </Button>
            <Button disabled={!view} onClick={() => openRecords('questions')}>
              造题记录
            </Button>
            <Button disabled={busy || !view || running || !ready} onClick={() => void onStart('run')}>
              立即测评
            </Button>
            <Button disabled={!view} onClick={() => openRecords('runs')}>
              评测记录
            </Button>
          </div>
        </form>
      </section>

      <div className="health-grid">
        <Card title="最近一次">
          <dl className="meta">
            <dt>recall@5</dt>
            <dd>{score(report?.recall_at_5)}</dd>
            <dt>top1</dt>
            <dd>{score(report?.top1)}</dd>
            <dt>未命中</dt>
            <dd>{whole(report?.misses)}</dd>
            <dt>p99</dt>
            <dd>{report?.p99_ms === undefined ? '—' : `${whole(report.p99_ms)} ms`}</dd>
            <dt>跑完</dt>
            <dd>{stampText(report?.ran_at)}</dd>
          </dl>
        </Card>
        <Card title="题面">
          <dl className="meta">
            <dt>题数</dt>
            <dd>{whole(view?.questions?.count)}</dd>
            <dt>造题模型</dt>
            <dd>
              {view?.questions?.llm_profile
                ? `${view.questions.llm_profile}（${view.questions.llm_model || '—'}）`
                : '—'}
            </dd>
            <dt>抄原文超限</dt>
            <dd>{whole(view?.questions?.overlap_violations)}</dd>
            <dt>生成于</dt>
            <dd>{stampText(view?.questions?.generated_at)}</dd>
            <dt>弃答空返回</dt>
            <dd>
              {report ? `${whole(report.abstain_empty)} / ${whole(report.abstain_queries)}` : '—'}
            </dd>
          </dl>
        </Card>
        <Card title="负反馈回归">
          <dl className="meta">
            <dt>回归题</dt>
            <dd>{whole(feedback?.count)}</dd>
            <dt>recall@5</dt>
            <dd>{score(feedbackReport?.recall_at_5 ?? undefined)}</dd>
            <dt>top1</dt>
            <dd>{score(feedbackReport?.top1 ?? undefined)}</dd>
            <dt>未命中</dt>
            <dd>{whole(feedbackReport?.misses)}</dd>
            <dt>跳过</dt>
            <dd>{whole(feedbackReport?.skipped)}</dd>
            <dt>跑完</dt>
            <dd>{stampText(feedbackReport?.ran_at)}</dd>
          </dl>
        </Card>
      </div>

      <section className="config-block eval-trend-block">
        <header className="overview-head">
          <h2>分数趋势</h2>
        </header>
        <p className="muted-hint">
          只画当前这套冻结题面的历次分数。负反馈回归题另计，不写进这张图，也不改
          data/eval-questions.json。页面不展示题面正文。
        </p>
        <EvalTrend rows={runRows} />
      </section>

      {drawer ? (
        <Modal wide title={drawer === 'questions' ? '造题记录' : '评测记录'} onClose={() => setDrawer(null)}>
          <div className="dialog-body">
          {recordError ? <Banner tone="bad" text={recordError} /> : null}
          {drawer === 'questions' ? (
            questionRows.length === 0 ? (
              <p className="empty">还没有造题记录。</p>
            ) : (
              <div className="table-wrap-new">
                <table className="eval-record-table eval-question-table">
                  <colgroup>
                    <col className="id" />
                    <col className="time" />
                    <col className="num" />
                    <col className="model" />
                    <col className="num" />
                    <col className="path" />
                  </colgroup>
                  <thead>
                    <tr>
                      <th>编号</th>
                      <th>时间</th>
                      <th>题数</th>
                      <th>模型</th>
                      <th>超限</th>
                      <th>文件</th>
                    </tr>
                  </thead>
                  <tbody>
                    {questionRows.map((row) => {
                      const model = row.llm_profile
                        ? `${row.llm_profile}（${row.llm_model || '—'}）`
                        : row.llm_model || '—'
                      return (
                        <tr key={row.id}>
                          <td>{row.id}</td>
                          <td>{stampText(row.created_at)}</td>
                          <td>{row.count}</td>
                          <td className="clip">
                            <HoverText text={model}>{model}</HoverText>
                          </td>
                          <td>{row.overlap_violations}</td>
                          <td className="mono clip">
                            <HoverText text={row.path}>{row.path}</HoverText>
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )
          ) : runRows.length === 0 ? (
            <p className="empty">还没有评测记录。</p>
          ) : (
            <div className="table-wrap-new">
              <table className="eval-record-table eval-run-table">
                <colgroup>
                  <col className="id" />
                  <col className="time" />
                  <col className="num" />
                  <col className="score" />
                  <col className="score" />
                  <col className="num" />
                  <col className="score" />
                  <col className="path" />
                </colgroup>
                <thead>
                  <tr>
                    <th>编号</th>
                    <th>时间</th>
                    <th>题面</th>
                    <th>recall@5</th>
                    <th>top1</th>
                    <th>未命中</th>
                    <th>p99</th>
                    <th>文件</th>
                  </tr>
                </thead>
                <tbody>
                  {runRows.map((row) => (
                    <tr key={row.id}>
                      <td>{row.id}</td>
                      <td>{stampText(row.created_at)}</td>
                      <td>{row.question_set_id ?? '—'}</td>
                      <td>{score(row.recall_at_5 ?? undefined)}</td>
                      <td>{score(row.top1 ?? undefined)}</td>
                      <td>{whole(row.misses ?? undefined)}</td>
                      <td>{row.p99_ms == null ? '—' : `${whole(row.p99_ms)} ms`}</td>
                      <td className="mono clip">
                        <HoverText text={row.path}>{row.path}</HoverText>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          </div>
        </Modal>
      ) : null}
    </div>
  )
}
