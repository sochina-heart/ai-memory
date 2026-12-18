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
  type ScheduleRun,
} from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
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

function History({ runs }: { runs: ScheduleRun[] }) {
  if (runs.length === 0) return <p className="empty">还没有运行记录。</p>
  return (
    <ul className="schedule-history">
      {runs.map((run) => (
        <li key={`${run.at}-${run.text}`}>
          <span className="schedule-history-time">{stampText(run.at)}</span>
          <span className={run.ok ? '' : 'schedule-failed'}>{run.text}</span>
        </li>
      ))}
    </ul>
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

  const refresh = useCallback(() => {
    loadEvalRecall(token)
      .then((next) => apply(next, !dirty.current))
      .catch((reason: unknown) => setError(errorText(reason)))
  }, [apply, token])

  useEffect(() => {
    const controller = new AbortController()
    loadEvalRecall(token, controller.signal)
      .then((next) => apply(next, true))
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setError(errorText(reason))
      })
    return () => controller.abort()
  }, [apply, token])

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
      </div>

      <section className="config-block">
        <header className="overview-head">
          <h2>最近记录</h2>
        </header>
        <History runs={view?.history ?? []} />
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
                <table className="eval-record-table">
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
                    {questionRows.map((row) => (
                      <tr key={row.id}>
                        <td>{row.id}</td>
                        <td>{stampText(row.created_at)}</td>
                        <td>{row.count}</td>
                        <td>{row.llm_profile ? `${row.llm_profile}（${row.llm_model || '—'}）` : row.llm_model || '—'}</td>
                        <td>{row.overlap_violations}</td>
                        <td className="mono">{row.path}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )
          ) : runRows.length === 0 ? (
            <p className="empty">还没有评测记录。</p>
          ) : (
            <div className="table-wrap-new">
              <table className="eval-record-table">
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
                      <td className="mono">{row.path}</td>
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
