import { useCallback, useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { createPortal } from 'react-dom'
import {
  decideConflict,
  decideConflicts,
  decideTagSuggest,
  draftGapCluster,
  applyTuningSuggest,
  decideCrossScope,
  errorText,
  isAbort,
  loadBriefCompressEval,
  loadCrossScope,
  loadFactAudit,
  loadGapQuestions,
  loadAiDecision,
  loadTuningSuggest,
  loadConflictReview,
  loadEvalAnswer,
  loadGapClusters,
  loadInjections,
  loadOnnxEval,
  loadRewriteEval,
  loadTagSuggest,
  revokeGapClusterDraft,
  sendInjectionReview,
  startConflictReview,
  startEvalAnswer,
  startGapClusters,
  startInjectionEval,
  startCrossScope,
  startFactAudit,
  startGapQuestions,
  startAiDecision,
  startRewriteEval,
  startTagSuggest,
  revertTuningSuggest,
  startTuningSuggest,
  type BriefCompressEvalItem,
  type BriefCompressEvalView,
  type ConflictReviewView,
  type CrossScopeSuggestion,
  type CrossScopeView,
  type ConflictSuggestion,
  type EvalAnswerResult,
  type EvalAnswerView,
  type EvalAnswerDiagnosis,
  type FactAuditFinding,
  type FactAuditView,
  type GapCluster,
  type GapQuestionItem,
  type GapQuestionsView,
  type AiDecisionItem,
  type AiDecisionView,
  type TuningRow,
  type TuningSuggestView,
  type GapClusterDraft,
  type GapClusterView,
  type InjectionRecord,
  type InjectionView,
  type OnnxEvalView,
  type RewriteEvalResult,
  type RewriteEvalView,
  type TagSuggestion,
  type TagSuggestView,
} from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { formatDateTime } from '../format.ts'
import { CopyButton } from '../components/CopyButton.tsx'
import { Pager, useLocalPagination } from '../components/Pager.tsx'
import { ConfirmDialog } from '../components/ConfirmDialog.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Card } from '../components/ui/Card.tsx'
import { ClearableInput } from '../components/ui/ClearableInput.tsx'
import { Modal } from '../components/ui/Modal.tsx'
import { Tag, type TagTone } from '../components/ui/Tag.tsx'
import { readEnum, useRoute } from '../route.tsx'
import { useSession } from '../session.tsx'

const VIEWS = [
  { value: 'answer', label: '答案评测' },
  { value: 'diagnosis', label: '诊断明细' },
  { value: 'gaps', label: '缺口聚类' },
  { value: 'gap-questions', label: '缺口提问' },
  { value: 'conflicts', label: '冲突建议' },
  { value: 'cross-scope', label: '跨项目迁移' },
  { value: 'ai-decision', label: 'AI 决策汇总' },
  { value: 'tags', label: '标签建议' },
  { value: 'fact-audit', label: '事实校验' },
  { value: 'tuning', label: '参数调优' },
  { value: 'injections', label: '注入标记' },
  { value: 'rerank-eval', label: '重排评测' },
  { value: 'injection-eval', label: '注入评测' },
  { value: 'rewrite-eval', label: '改写评测' },
  { value: 'brief-compress', label: '简报压缩' },
] as const

const VALUES = VIEWS.map((item) => item.value)

/** 视图分两组：离线效果评测和日常巡检，避免一排平铺标签没有层次。 */
const TAB_GROUPS: { label: string; tabs: string[] }[] = [
  {
    label: '效果评测',
    tabs: ['answer', 'diagnosis', 'rerank-eval', 'injection-eval', 'rewrite-eval', 'brief-compress'],
  },
  {
    label: '记忆巡检',
    tabs: [
      'gaps',
      'gap-questions',
      'conflicts',
      'cross-scope',
      'ai-decision',
      'tags',
      'fact-audit',
      'tuning',
      'injections',
    ],
  },
]

const VIEW_LABEL: Record<string, string> = Object.fromEntries(
  VIEWS.map((item) => [item.value, item.label]),
)

/** 面板头：标签已经说明当前视图，这里只留一句用途和右侧动作，不再重复标题。 */
function DiagHead({
  title,
  children,
}: {
  title: string
  hint?: string
  children?: ReactNode
}) {
  if (!children) return <h2 className="sr-only">{title}</h2>
  return (
    <header className="diag-head">
      <h2 className="sr-only">{title}</h2>
      <div className="diag-head-actions">{children}</div>
    </header>
  )
}

/** 列表行只占一行：超出省略，悬停看全文，完整内容在「查看」弹窗里。 */
function Ellipsis({ text, code }: { text: string; code?: boolean }) {
  if (!text) return <span>—</span>
  if (code) {
    return (
      <code className="diag-ellipsis" title={text}>
        {text}
      </code>
    )
  }
  return (
    <span className="diag-ellipsis" title={text}>
      {text}
    </span>
  )
}

type DetailItem = {
  label: string
  value: ReactNode
  copy?: string
  wide?: boolean
}

/** 行详情弹窗：完整 id、长文本和次要字段都放在这里，列表里不再铺开。 */
function DetailDialog({
  title,
  items,
  sections,
  onClose,
}: {
  title: string
  items: DetailItem[]
  sections?: { label: string; text: string }[]
  onClose: () => void
}) {
  return createPortal(
    <Modal
      title={title}
      wide
      onClose={onClose}
      footer={<Button onClick={onClose}>关闭</Button>}
    >
      <dl className="diag-detail">
        {items.map((item) => (
          <div key={item.label} className={item.wide ? 'wide' : undefined}>
            <dt>{item.label}</dt>
            <dd>
              <span className="diag-detail-value">
                {item.copy && typeof item.value === 'string' ? (
                  <code>{item.value}</code>
                ) : (
                  item.value
                )}
              </span>
              {item.copy ? <CopyButton text={item.copy} /> : null}
            </dd>
          </div>
        ))}
      </dl>
      {sections?.map((section) => (
        <section className="diag-detail-section" key={section.label}>
          <h3>{section.label}</h3>
          <p>{section.text || '—'}</p>
        </section>
      ))}
    </Modal>,
    document.body,
  )
}

/** 诊断页统一的空状态：一句结论加一句下一步。 */
function DiagEmpty({ title }: { title: string; hint?: string }) {
  return (
    <div className="diag-empty">
      <strong>{title}</strong>
    </div>
  )
}

function DiagMeta({ children }: { children: ReactNode }) {
  return <p className="diag-meta">{children}</p>
}

type DiagStatTone = 'good' | 'bad' | 'warn' | 'accent'

type DiagStatItem = {
  label: string
  value: ReactNode
  tone?: DiagStatTone
  /** 状态词（已开 / 就绪 / 是）用胶囊展示，不再当成大数字。 */
  state?: boolean
  /** 较长的文字值用小一号字号。 */
  text?: boolean
}

/** 指标带：紧凑读数条。数值是主角，状态词用带颜色圆点的胶囊。 */
function DiagStats({
  label,
  items,
  inset,
}: {
  label: string
  items: DiagStatItem[]
  inset?: boolean
}) {
  return (
    <section
      className={inset ? 'diag-readout diag-readout--inset' : 'diag-readout'}
      aria-label={label}
    >
      {items.map((item) => (
        <div className="diag-stat" key={item.label}>
          <span className="diag-stat-label">{item.label}</span>
          {item.state ? (
            <span className={`diag-state${item.tone ? ` ${item.tone}` : ''}`}>
              <i aria-hidden="true" />
              {item.value}
            </span>
          ) : (
            <strong
              className={[
                'diag-stat-value',
                item.text ? 'text' : '',
                item.tone ?? '',
              ]
                .filter(Boolean)
                .join(' ')}
            >
              {item.value}
            </strong>
          )}
        </div>
      ))}
    </section>
  )
}

function DiagTabs({ value, onChange }: { value: string; onChange: (next: string) => void }) {
  return (
    <nav className="diag-tabs" aria-label="智能诊断视图">
      {TAB_GROUPS.map((group) => (
        <div className="diag-tab-group" key={group.label}>
          <span className="diag-tab-label">{group.label}</span>
          <div className="diag-tab-items" role="group" aria-label={group.label}>
            {group.tabs.map((tab) => (
              <button
                key={tab}
                type="button"
                aria-pressed={tab === value}
                onClick={() => onChange(tab)}
              >
                {VIEW_LABEL[tab] ?? tab}
              </button>
            ))}
          </div>
        </div>
      ))}
    </nav>
  )
}

const DIAGNOSIS_LABEL: Record<string, string> = {
  retrieval_miss: '检索未命中',
  retrieval_gap: '检索缺口',
  answer_gap: '回答缺口',
  low_quality: '低质量回答',
  health_flag: '健康标记',
  low_confidence: '低置信引用',
}

function diagnosisTone(kind: string): TagTone {
  if (kind === 'retrieval_miss' || kind === 'retrieval_gap') return 'danger'
  if (kind === 'answer_gap' || kind === 'low_quality') return 'warning'
  return 'info'
}

/** 后端不一定给了 reason，按类型补一句人话，避免列表里出现空行。 */
function diagnosisReason(item: EvalAnswerDiagnosis): string {
  if (item.reason) return item.reason
  if (item.health) return `巡检标记：${HEALTH_LABEL[item.health] ?? item.health}`
  if (item.kind === 'retrieval_miss' || item.kind === 'retrieval_gap') return '检索没有命中这条记忆。'
  if (item.kind === 'low_confidence') return '引用记忆的置信度低于阈值。'
  return ''
}

function diagnosisCount(items: EvalAnswerDiagnosis[], kinds: string[]): number {
  return items.filter((item) => kinds.includes(item.kind)).length
}

const HEALTH_LABEL: Record<string, string> = {
  cold: '冷却',
  expired: '过期',
  stale: '过时',
  global_without_project: '无项目',
  secret_without_ref: '密钥无引用',
  orphan_fact: '孤立事实',
}

const SOURCE_LABEL: Record<string, string> = {
  distilled_fact: '事实层',
  daily_summary: '摘要层',
  topic_card: '主题卡',
  document: '文档',
  dedupe: '去重',
  layer: '分层',
  'near-dup': '近重',
  contradiction: '矛盾',
  llm: '模型',
}

const RISK_LABEL: Record<string, string> = {
  high: '高风险',
  medium: '中风险',
  low: '低风险',
  safe: '安全',
}

const INJECTION_KIND_LABEL: Record<string, string> = {
  override: '指令覆盖',
  role: '角色扮演',
  discussion: '讨论',
  benign: '正常文本',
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
  const [detail, setDetail] = useState<EvalAnswerResult | null>(null)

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
        hint="逐题判定记忆能否支撑回答"
      >
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '评测中…' : '运行答案评测'}
        </Button>
      </DiagHead>
      <DiagStats
        label="答案级评测摘要"
        items={[
          { label: '题数', value: countOf(summary.queries) },
          {
            label: '正确',
            value: countOf(summary.correct),
            tone: countOf(summary.correct) > 0 ? 'good' : undefined,
          },
          {
            label: '部分',
            value: countOf(summary.partial),
            tone: countOf(summary.partial) > 0 ? 'warn' : undefined,
          },
          {
            label: '错误',
            value: countOf(summary.wrong),
            tone: countOf(summary.wrong) > 0 ? 'bad' : undefined,
          },
          {
            label: '检索未命中',
            value: `${Math.round((1 - Number(summary.retrieval_recall ?? 0)) * 1000) / 10}%`,
            tone: countOf(summary.retrieval_recall) === 0 ? 'bad' : undefined,
          },
          {
            label: '答案准确率',
            value: `${Math.round(Number(summary.accuracy ?? 0) * 1000) / 10}%`,
            tone: 'accent',
          },
        ]}
      />
      <DiagMeta>
        {textOf(view.meta.ran_at) ? `上次运行 ${formatDateTime(textOf(view.meta.ran_at))} · ` : ''}
        模型 {textOf(summary.model) || textOf(view.meta.model) || '—'} · 取前{' '}
        {countOf(view.top_k)} 条。
      </DiagMeta>
      <Card
        title="逐题结果"
        className="diag-card"
        actions={<span className="diag-count">{view.results.length} 条</span>}
      >
        {view.results.length === 0 ? (
          <DiagEmpty title="还没有逐题报告" hint="先运行一次评测。" />
        ) : (
          <>
            <div className="diag-table">
              <table className="diag-table-inner">
                <colgroup>
                  <col style={{ width: '26%' }} />
                  <col style={{ width: '88px' }} />
                  <col style={{ width: '78px' }} />
                  <col style={{ width: '28%' }} />
                  <col />
                  <col style={{ width: '76px' }} />
                </colgroup>
                <thead>
                  <tr>
                    <th>问题</th>
                    <th>判定</th>
                    <th>命中</th>
                    <th>回答</th>
                    <th>依据</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {view.results.slice(start, start + pageSize).map((row) => (
                    <tr key={row.id}>
                      <td>
                        <Ellipsis text={row.question} />
                      </td>
                      <td>
                        <Tag tone={verdictTone(row.verdict)}>
                          {VERDICT_LABEL[row.verdict] ?? row.verdict}
                        </Tag>
                      </td>
                      <td className="diag-cell-nowrap">
                        {row.rank > 0 ? `#${row.rank}` : '未命中'}
                      </td>
                      <td>
                        <Ellipsis text={row.answer} />
                      </td>
                      <td>
                        <Ellipsis text={row.judge_reason || '—'} />
                      </td>
                      <td>
                        <Button size="sm" onClick={() => setDetail(row)}>
                          查看
                        </Button>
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
      {detail ? (
        <DetailDialog
          title="答案评测记录"
          onClose={() => setDetail(null)}
          items={[
            { label: '来源 id', value: detail.id, copy: detail.id, wide: true },
            {
              label: '判定',
              value: (
                <Tag tone={verdictTone(detail.verdict)}>
                  {VERDICT_LABEL[detail.verdict] ?? detail.verdict}
                </Tag>
              ),
            },
            { label: '命中', value: detail.rank > 0 ? `#${detail.rank}` : '未命中' },
            { label: '置信度', value: detail.confidence || '—' },
            {
              label: '耗时',
              value: `检索 ${detail.search_ms}ms · 回答 ${detail.answer_ms}ms · 判定 ${detail.judge_ms}ms`,
            },
            { label: '问题', value: detail.question, wide: true },
          ]}
          sections={[
            { label: '回答', text: detail.answer },
            { label: '判定依据', text: detail.judge_reason },
            { label: '引用', text: detail.citations.join('\n') },
          ]}
        />
      ) : null}
    </div>
  )
}

/** 诊断条目单独成页：答案评测只保留逐题表，长列表不再把同一屏撑到几屏高。 */
function DiagnosisPanel() {
  const { token } = useSession()
  const [view, setView] = useState<EvalAnswerView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [busy, setBusy] = useState(false)
  const [detail, setDetail] = useState<EvalAnswerDiagnosis | null>(null)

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
    total: view?.diagnosis.length ?? 0,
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

  const items = view.diagnosis
  const summary = view.summary
  return (
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <DiagHead
        title="诊断明细"
        hint="汇总检索、回答与巡检缺口"
      >
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '评测中…' : '运行答案评测'}
        </Button>
      </DiagHead>
      <DiagStats
        label="诊断分布"
        items={[
          { label: '条目', value: items.length },
          {
            label: '检索未命中',
            value: diagnosisCount(items, ['retrieval_miss', 'retrieval_gap']),
            tone:
              diagnosisCount(items, ['retrieval_miss', 'retrieval_gap']) > 0 ? 'bad' : undefined,
          },
          {
            label: '回答缺口',
            value: diagnosisCount(items, ['answer_gap', 'low_quality']),
            tone: diagnosisCount(items, ['answer_gap', 'low_quality']) > 0 ? 'warn' : undefined,
          },
          {
            label: '健康标记',
            value: diagnosisCount(items, ['health_flag']),
            tone: diagnosisCount(items, ['health_flag']) > 0 ? 'warn' : undefined,
          },
          { label: '低置信引用', value: diagnosisCount(items, ['low_confidence']) },
          { label: '答案准确率', value: `${Math.round(Number(summary.accuracy ?? 0) * 1000) / 10}%`, tone: 'accent' },
        ]}
      />
      <DiagMeta>
        {textOf(view.meta.ran_at) ? `上次运行 ${formatDateTime(textOf(view.meta.ran_at))} · ` : ''}
        共 {items.length} 项。
      </DiagMeta>
      <Card
        title="诊断条目"
        className="diag-card"
        actions={<span className="diag-count">{items.length} 项</span>}
      >
        {items.length === 0 ? (
          <DiagEmpty title="没有需要提示的问题" hint="先运行一次评测。" />
        ) : (
          <>
            <ul className="diag-diagnosis">
              {items.slice(start, start + pageSize).map((item, index) => {
                const reason = diagnosisReason(item)
                return (
                  <li key={`${item.kind}-${start + index}`}>
                    <Tag tone={diagnosisTone(item.kind)}>
                      {DIAGNOSIS_LABEL[item.kind] ?? item.kind}
                    </Tag>
                    <div className="diag-diagnosis-body">
                      <Ellipsis
                        text={[item.question, reason].filter(Boolean).join(' · ')}
                      />
                    </div>
                    <div className="diag-diagnosis-action">
                      <Button size="sm" onClick={() => setDetail(item)}>
                        查看
                      </Button>
                    </div>
                  </li>
                )
              })}
            </ul>
            <Pager {...pager} />
          </>
        )}
      </Card>
      {detail ? (
        <DetailDialog
          title="诊断详情"
          onClose={() => setDetail(null)}
          items={[
            {
              label: '类型',
              value: (
                <Tag tone={diagnosisTone(detail.kind)}>
                  {DIAGNOSIS_LABEL[detail.kind] ?? detail.kind}
                </Tag>
              ),
            },
            { label: '记忆 id', value: detail.memory_ids.join(', '), copy: detail.memory_ids.join('\n'), wide: true },
            ...(detail.verdict
              ? [{ label: '判定', value: VERDICT_LABEL[detail.verdict] ?? detail.verdict }]
              : []),
          ]}
          sections={[
            { label: '问题', text: detail.question ?? '' },
            { label: '说明', text: diagnosisReason(detail) },
          ]}
        />
      ) : null}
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
  const [clusterDetail, setClusterDetail] = useState<GapCluster | null>(null)
  const [draftDetail, setDraftDetail] = useState<GapClusterDraft | null>(null)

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
        hint="聚类未命中查询，可转成记忆草稿"
      >
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '聚类中…' : '运行缺口聚类'}
        </Button>
      </DiagHead>
      <DiagStats
        label="检索缺口聚类摘要"
        items={[
          { label: '取样缺口', value: countOf(view.meta.source_count) },
          { label: '主题簇', value: countOf(view.meta.cluster_count), tone: 'accent' },
          { label: '未归类', value: countOf(view.meta.unclustered) },
          {
            label: '回退',
            value: view.meta.fallback === true ? '是' : '否',
            state: true,
            tone: view.meta.fallback === true ? 'bad' : 'good',
          },
        ]}
      />
      <DiagMeta>
        {textOf(view.meta.ran_at) ? `上次运行 ${formatDateTime(textOf(view.meta.ran_at))} · ` : ''}
        回看 {view.days} 天 · 最多 {view.limit} 条。
      </DiagMeta>
      <Card
        title="主题簇"
        className="diag-card"
        actions={<span className="diag-count">{view.clusters.length} 簇</span>}
      >
        {view.clusters.length === 0 ? (
          <DiagEmpty title="还没有聚类结果" hint="先运行一次缺口聚类。" />
        ) : (
          <>
            <div className="diag-table">
              <table className="diag-table-inner">
                <colgroup>
                  <col style={{ width: '22%' }} />
                  <col style={{ width: '30%' }} />
                  <col />
                  <col style={{ width: '72px' }} />
                  <col style={{ width: '160px' }} />
                </colgroup>
                <thead>
                  <tr>
                    <th>主题簇</th>
                    <th>代表查询</th>
                    <th>建议</th>
                    <th>条数</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {view.clusters
                    .slice(clusterPage.start, clusterPage.start + clusterPage.pageSize)
                    .map((cluster, index) => {
                      const queriesText =
                        cluster.queries.length > 2
                          ? `${cluster.queries.slice(0, 2).join(' / ')} 等 ${cluster.queries.length} 条`
                          : cluster.queries.join(' / ')
                      return (
                        <tr key={`${cluster.label}-${index}`}>
                          <td>
                            <Ellipsis text={cluster.label} />
                          </td>
                          <td>
                            <Ellipsis text={queriesText} />
                          </td>
                          <td>
                            <Ellipsis text={cluster.suggestion} />
                          </td>
                          <td>{cluster.count} 条</td>
                          <td>
                            <div className="row-actions">
                              <Button size="sm" onClick={() => setClusterDetail(cluster)}>
                                查看
                              </Button>
                              {view.draft_enabled ? (
                                <Button
                                  size="sm"
                                  disabled={busy}
                                  onClick={() => makeDraft(clusterPage.start + index)}
                                >
                                  生成草稿
                                </Button>
                              ) : null}
                            </div>
                          </td>
                        </tr>
                      )
                    })}
                </tbody>
              </table>
            </div>
            <Pager {...clusterPage.pager} />
          </>
        )}
      </Card>
      {view.drafts.length > 0 ? (
        <Card
          title="候选记忆草稿"
          className="diag-card"
          actions={<span className="diag-count">{view.drafts.length} 条</span>}
        >
          <div className="diag-table">
            <table className="diag-table-inner">
              <colgroup>
                <col />
                <col style={{ width: '96px' }} />
                <col style={{ width: '150px' }} />
              </colgroup>
              <thead>
                <tr>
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
                        <Ellipsis text={item.label} />
                      </td>
                      <td>
                        <Tag tone={item.status === 'revoked' ? 'info' : 'warning'}>
                          {item.status === 'revoked' ? '已撤回' : '待审核'}
                        </Tag>
                      </td>
                      <td>
                        <div className="row-actions">
                          <Button size="sm" onClick={() => setDraftDetail(item)}>
                            查看
                          </Button>
                          {item.status === 'draft' ? (
                            <Button
                              size="sm"
                              disabled={busy}
                              onClick={() => revokeDraft(item.memory_id)}
                            >
                              撤回
                            </Button>
                          ) : null}
                        </div>
                      </td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
          <Pager {...draftPage.pager} />
        </Card>
      ) : null}
      {clusterDetail ? (
        <DetailDialog
          title="主题簇详情"
          onClose={() => setClusterDetail(null)}
          items={[
            { label: '主题簇', value: clusterDetail.label, wide: true },
            { label: '缺口编号', value: clusterDetail.gap_ids.join(', '), copy: clusterDetail.gap_ids.join('\n'), wide: true },
            { label: '命中条数', value: `${clusterDetail.count} 条` },
          ]}
          sections={[
            { label: '代表查询', text: clusterDetail.queries.join('\n') },
            { label: '建议', text: clusterDetail.suggestion },
          ]}
        />
      ) : null}
      {draftDetail ? (
        <DetailDialog
          title="候选草稿详情"
          onClose={() => setDraftDetail(null)}
          items={[
            { label: '记忆 id', value: draftDetail.memory_id, copy: draftDetail.memory_id, wide: true },
            { label: '主题簇', value: draftDetail.label, wide: true },
            { label: '项目', value: draftDetail.project || '—' },
            {
              label: '状态',
              value: draftDetail.status === 'revoked' ? '已撤回' : '待审核',
            },
            { label: '创建时间', value: formatDateTime(draftDetail.created_at) },
            { label: '撤回时间', value: formatDateTime(draftDetail.revoked_at) },
          ]}
        />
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
  const [detail, setDetail] = useState<ConflictSuggestion | null>(null)
  const [report, setReport] = useState('')
  const [pending, setPending] = useState<{
    suggestion: ConflictSuggestion
    decision: 'accepted' | 'dismissed' | 'revoked'
  } | null>(null)
  const [actionFilter, setActionFilter] = useState('')
  const [selected, setSelected] = useState<Set<string>>(() => new Set())
  const [pendingBatch, setPendingBatch] = useState<'accepted' | 'dismissed' | null>(null)
  const [batchPreview, setBatchPreview] = useState('')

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

  const visibleSuggestions = (view?.suggestions ?? []).filter((item) =>
    actionFilter ? item.action === actionFilter : true,
  )
  const suggestionPage = useLocalPagination({
    total: visibleSuggestions.length,
    resetKey: `${report}:${actionFilter}:${textOf(view?.meta?.ran_at)}`,
  })
  const pendingVisible = visibleSuggestions.filter(
    (item) => !item.decision || item.decision.decision === 'revoked',
  )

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

  async function previewBatch(decision: 'accepted' | 'dismissed') {
    const ids = pendingVisible
      .filter((item) => selected.has(item.suggestion_id))
      .map((item) => item.suggestion_id)
    if (ids.length === 0) {
      setNotice('先勾选待处理的建议。')
      return
    }
    setBusy(true)
    try {
      const next = await decideConflicts(
        ids,
        decision,
        token,
        false,
        view?.selected_report || undefined,
      )
      const rows = next.batch?.items ?? []
      const blocked = rows.filter((item) => !item.ok)
      setBatchPreview(
        `将${decision === 'accepted' ? '确认' : '忽略'} ${rows.length} 条` +
          (blocked.length ? `，其中 ${blocked.length} 条因评测 gold 被拦住` : '') +
          `：${rows
            .slice(0, 6)
            .map((item) => item.suggestion_id)
            .join('、')}${rows.length > 6 ? '…' : ''}。确认后才会写入。`,
      )
      setPendingBatch(decision)
      setError(null)
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  async function submitBatch() {
    if (!pendingBatch) return
    const ids = pendingVisible
      .filter((item) => selected.has(item.suggestion_id))
      .map((item) => item.suggestion_id)
    setBusy(true)
    try {
      const next = await decideConflicts(
        ids,
        pendingBatch,
        token,
        true,
        view?.selected_report || undefined,
      )
      setView(next)
      setSelected(new Set())
      setPendingBatch(null)
      setError(null)
      setNotice(
        `批量完成，成功 ${next.batch?.succeeded ?? 0} 条，跳过 ${next.batch?.skipped ?? 0} 条，失败 ${next.batch?.failed ?? 0} 条。`,
      )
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
        hint="巡检近重与矛盾，确认后标记失效"
      >
        {view.reports.length > 1 ? (
          <label className="diag-select">
            历史报告
            <select value={report} onChange={(event) => setReport(event.target.value)}>
              {view.reports.map((item) => (
                <option key={item.name} value={item.latest ? '' : item.name}>
                  {item.latest ? '最新' : '历史'} · {formatDateTime(item.ran_at)} ·{' '}
                  {item.suggestions} 条
                </option>
              ))}
            </select>
          </label>
        ) : null}
        <label className="diag-select">
          动作
          <select value={actionFilter} onChange={(event) => setActionFilter(event.target.value)}>
            <option value="">全部</option>
            {Object.entries(ACTION_LABEL).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '巡检中…' : '运行冲突巡检'}
        </Button>
      </DiagHead>
      {view.report_error ? <Banner tone="bad" text={view.report_error} /> : null}
      <DiagStats
        label="冲突巡检摘要"
        items={[
          { label: '候选对', value: countOf(meta.pairs) },
          {
            label: '建议取代',
            value: countOf(meta.supersede),
            tone: countOf(meta.supersede) > 0 ? 'bad' : undefined,
          },
          {
            label: '过时',
            value: countOf(meta.stale),
            tone: countOf(meta.stale) > 0 ? 'warn' : undefined,
          },
          {
            label: '矛盾',
            value: countOf(meta.conflict),
            tone: countOf(meta.conflict) > 0 ? 'bad' : undefined,
          },
          { label: '重复', value: countOf(meta.duplicate) },
          { label: '归档', value: countOf(meta.archived) },
        ]}
      />
      <DiagMeta>
        {textOf(meta.ran_at) ? `上次运行 ${formatDateTime(textOf(meta.ran_at))} · ` : ''}
        最多 {view.limit} 对
        {view.archive_low
          ? ` · 近重低于 ${view.archive_low_score ?? 0.8} 或跨层低于 ${view.archive_low_layer_score ?? 0.5} 会归档`
          : ''}
        。
      </DiagMeta>
      <Card
        title="建议"
        className="diag-card"
        actions={<span className="diag-count">{view.suggestions.length} 条</span>}
      >
        {visibleSuggestions.length === 0 ? (
          <DiagEmpty title="还没有建议" hint="先运行一次巡检，或换一个动作过滤。" />
        ) : (
          <>
            <div className="batch-toolbar" role="group" aria-label="批量处理冲突建议">
              <span className="batch-count">已选 {selected.size} 条</span>
              <Button
                size="sm"
                variant="primary"
                disabled={busy || selected.size === 0}
                onClick={() => void previewBatch('accepted')}
              >
                批量确认
              </Button>
              <Button
                size="sm"
                disabled={busy || selected.size === 0}
                onClick={() => void previewBatch('dismissed')}
              >
                批量忽略
              </Button>
            </div>
            <div className="diag-table">
              <table className="diag-table-inner">
                <colgroup>
                  <col style={{ width: '36px' }} />
                  <col style={{ width: '84px' }} />
                  <col style={{ width: '96px' }} />
                  <col style={{ width: '26%' }} />
                  <col />
                  <col style={{ width: '88px' }} />
                  <col style={{ width: '200px' }} />
                </colgroup>
                <thead>
                  <tr>
                    <th aria-label="选择" />
                    <th>动作</th>
                    <th>来源</th>
                    <th>建议</th>
                    <th>理由</th>
                    <th>状态</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {visibleSuggestions
                    .slice(suggestionPage.start, suggestionPage.start + suggestionPage.pageSize)
                    .map((item) => (
                      <tr key={item.suggestion_id}>
                        <td>
                          {!item.decision || item.decision.decision === 'revoked' ? (
                            <input
                              type="checkbox"
                              checked={selected.has(item.suggestion_id)}
                              onChange={() =>
                                setSelected((current) => {
                                  const next = new Set(current)
                                  if (next.has(item.suggestion_id)) next.delete(item.suggestion_id)
                                  else next.add(item.suggestion_id)
                                  return next
                                })
                              }
                              aria-label={`选择 ${item.suggestion_id}`}
                            />
                          ) : null}
                        </td>
                        <td>
                          <Tag tone={actionTone(item.action)}>
                            {ACTION_LABEL[item.action] ?? item.action}
                          </Tag>
                        </td>
                        <td>
                          <span className="diag-sub">
                            {SOURCE_LABEL[item.source] ?? item.source}
                          </span>
                        </td>
                        <td>
                          {item.suggested ? (
                            <Ellipsis text={item.suggested} />
                          ) : (
                            <span className="diag-sub">—</span>
                          )}
                        </td>
                        <td>
                          <Ellipsis text={item.reason || '—'} />
                        </td>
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
                            <span className="diag-sub">待处理</span>
                          )}
                        </td>
                        <td>
                          <div className="row-actions">
                            <Button size="sm" onClick={() => setDetail(item)}>
                              查看
                            </Button>
                            {item.decision?.decision === 'accepted' && item.decision.applied ? (
                              <Button
                                size="sm"
                                disabled={busy}
                                onClick={() => setPending({ suggestion: item, decision: 'revoked' })}
                              >
                                撤回失效
                              </Button>
                            ) : !item.decision || item.decision.decision === 'revoked' ? (
                              <>
                                <Button
                                  size="sm"
                                  disabled={busy}
                                  onClick={() =>
                                    setPending({ suggestion: item, decision: 'accepted' })
                                  }
                                >
                                  确认
                                </Button>
                                <Button
                                  size="sm"
                                  disabled={busy}
                                  onClick={() =>
                                    setPending({ suggestion: item, decision: 'dismissed' })
                                  }
                                >
                                  忽略
                                </Button>
                              </>
                            ) : null}
                          </div>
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
      {detail ? (
        <DetailDialog
          title="冲突建议详情"
          onClose={() => setDetail(null)}
          items={[
            {
              label: '动作',
              value: (
                <Tag tone={actionTone(detail.action)}>
                  {ACTION_LABEL[detail.action] ?? detail.action}
                </Tag>
              ),
            },
            { label: '来源', value: SOURCE_LABEL[detail.source] ?? detail.source },
            { label: '左侧 id', value: detail.left_id, copy: detail.left_id, wide: true },
            { label: '右侧 id', value: detail.right_id, copy: detail.right_id, wide: true },
            { label: '保留 id', value: detail.keep_id || '—', copy: detail.keep_id ?? undefined },
            { label: '失效 id', value: detail.drop_id || '—', copy: detail.drop_id ?? undefined },
            { label: '相似度', value: detail.score ?? '—' },
            { label: '耗时', value: `${detail.elapsed_ms}ms` },
            {
              label: '处理状态',
              value: detail.decision
                ? detail.decision.decision === 'accepted'
                  ? '已确认'
                  : detail.decision.decision === 'revoked'
                    ? '已撤回'
                    : '已忽略'
                : '待处理',
            },
          ]}
          sections={[
            { label: '建议', text: detail.suggested },
            { label: '理由', text: detail.reason },
            ...(detail.decision?.decided_at
              ? [{ label: '处理时间', text: formatDateTime(detail.decision.decided_at) }]
              : []),
          ]}
        />
      ) : null}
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
      {pendingBatch ? (
        <ConfirmDialog
          title={pendingBatch === 'accepted' ? '确认批量处理建议' : '确认批量忽略建议'}
          body={batchPreview}
          confirmLabel={pendingBatch === 'accepted' ? '确认' : '忽略'}
          danger={pendingBatch === 'accepted'}
          busy={busy}
          onConfirm={() => void submitBatch()}
          onCancel={() => setPendingBatch(null)}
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
  const [detail, setDetail] = useState<InjectionRecord | null>(null)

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
        hint="标记可疑文本，只记录不拦截"
      />
      <div className="diag-filters">
        <label className="diag-field">
          <span>记忆 id</span>
          <ClearableInput
            value={memoryId}
            maxLength={128}
            placeholder="按记忆 id 筛选"
            onChange={setMemoryId}
            onClear={() => setMemoryId('')}
            clearLabel="清除记忆 id 筛选"
          />
        </label>
        <div className="diag-filter-actions">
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
      <DiagStats
        label="注入标记摘要"
        items={[
          {
            label: '写入检测',
            value: view.enabled.write ? '已开' : '关闭',
            state: true,
            tone: view.enabled.write ? 'good' : 'bad',
          },
          {
            label: '检索检测',
            value: view.enabled.search ? '已开' : '关闭',
            state: true,
            tone: view.enabled.search ? 'good' : 'bad',
          },
          { label: '命中阈值', value: `${Math.round(Number(view.threshold) * 100)}%` },
          { label: '高风险阈值', value: `${Math.round(Number(view.high) * 100)}%` },
          { label: '记录数', value: countOf(view.count), tone: 'accent' },
        ]}
      />
      <Card
        title="检测记录"
        className="diag-card"
        actions={<span className="diag-count">{view.records.length} 条</span>}
      >
        {view.records.length === 0 ? (
          <DiagEmpty title="暂无命中记录" hint="先运行一次巡检。" />
        ) : (
          <>
            <div className="diag-table">
              <table className="diag-table-inner">
                <colgroup>
                  <col style={{ width: '72px' }} />
                  <col style={{ width: '92px' }} />
                  <col style={{ width: '80px' }} />
                  <col style={{ width: '64px' }} />
                  <col style={{ width: '168px' }} />
                  <col style={{ width: '160px' }} />
                </colgroup>
                <thead>
                  <tr>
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
                        <td>{record.stage === 'write' ? '写入' : '检索'}</td>
                        <td>
                          <Tag tone={record.risk === 'high' ? 'danger' : 'warning'}>
                            {RISK_LABEL[record.risk] ?? record.risk}
                          </Tag>
                        </td>
                        <td>{record.score.toFixed(3)}</td>
                        <td>{record.hits}</td>
                        <td className="diag-cell-nowrap">{formatDateTime(record.last_seen_at)}</td>
                        <td>
                          <div className="row-actions">
                            <Button size="sm" onClick={() => setDetail(record)}>
                              查看
                            </Button>
                            <Button
                              size="sm"
                              disabled={busy === record.memory_id}
                              onClick={() => sendReview(record.memory_id)}
                            >
                              {busy === record.memory_id ? '送审中…' : '送审'}
                            </Button>
                          </div>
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
      {detail ? (
        <DetailDialog
          title="注入检测记录"
          onClose={() => setDetail(null)}
          items={[
            { label: '记忆 id', value: detail.memory_id, copy: detail.memory_id, wide: true },
            { label: '阶段', value: detail.stage === 'write' ? '写入' : '检索' },
            {
              label: '风险',
              value: (
                <Tag tone={detail.risk === 'high' ? 'danger' : 'warning'}>
                  {RISK_LABEL[detail.risk] ?? detail.risk}
                </Tag>
              ),
            },
            { label: '分数', value: detail.score.toFixed(4) },
            { label: '模型', value: detail.model || '—' },
            { label: '命中次数', value: detail.hits },
            { label: '首次出现', value: formatDateTime(detail.first_seen_at) },
            { label: '最近出现', value: formatDateTime(detail.last_seen_at) },
          ]}
        />
      ) : null}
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
  const [rerankDetail, setRerankDetail] = useState<Record<string, unknown> | null>(null)
  const [sampleDetail, setSampleDetail] = useState<Record<string, unknown> | null>(null)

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
  const recallBaseline = Number(summary.baseline_recall_at_5 ?? 0)
  const recallAfter = Number(summary.rerank_recall_at_5 ?? 0)
  const top1Baseline = Number(summary.baseline_top1 ?? 0)
  const top1After = Number(summary.rerank_top1 ?? 0)

  return (
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      {kind === 'injection' && view.error ? <Banner tone="bad" text={view.error} /> : null}
      <DiagHead
        title={kind === 'rerank' ? '重排评测' : '注入评测'}
        hint={
          kind === 'rerank'
            ? '对比 RRF 名次与本地重排结果'
            : '用注入样例集量召回与误报'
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
          variant="default"
          className="refresh"
          disabled={loading}
          onClick={() => setReloadKey((value) => value + 1)}
        >
          {loading ? '读取中' : '刷新'}
        </Button>
      </DiagHead>
      <DiagStats
        label="本地模型状态"
        items={[
          {
            label: '开关',
            value: status.enabled ? '已开' : '关闭',
            state: true,
            tone: status.enabled ? 'good' : 'bad',
          },
          {
            label: '模型就绪',
            value: status.ready ? '就绪' : '缺失',
            state: true,
            tone: status.ready ? 'good' : 'bad',
          },
          {
            label: '已加载',
            value: status.loaded ? '是' : '否',
            state: true,
            tone: status.loaded ? 'good' : undefined,
          },
          {
            label: '预热',
            value: status.warmup
              ? status.warmup.ok
                ? `${status.warmup.elapsed_ms}ms`
                : '失败'
              : '未执行',
            state: !status.warmup || !status.warmup.ok,
            tone: status.warmup && !status.warmup.ok ? 'bad' : undefined,
          },
          {
            label: '调用 / 回退',
            value: (
              <>
                {countOf(stats.calls)} /{' '}
                <span className={failures > 0 ? 'diag-value-alert' : undefined}>{failures}</span>
              </>
            ),
          },
          {
            label: '最近耗时',
            value: `${countOf(stats.last_ms)}ms`,
          },
          {
            label: '平均耗时',
            value: `${countOf(stats.avg_ms)}ms`,
          },
        ]}
      />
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
            hint={
              kind === 'rerank'
                ? '运行 scripts/eval-rerank.py 生成。'
                : '运行 scripts/eval-injection.py 生成。'
            }
          />
        ) : (
          <>
            <DiagMeta>
              运行时间 {formatDateTime(textOf(meta.ran_at)) || '—'} · 文件 <code>{view.directory}/latest.json</code>
            </DiagMeta>
            {kind === 'rerank' ? (
              <DiagStats
                inset
                label="重排评测摘要"
                items={[
                  {
                    label: 'recall@5 前 / 后',
                    value: `${pctOf(summary.baseline_recall_at_5)} → ${pctOf(summary.rerank_recall_at_5)}`,
                    tone: recallAfter >= recallBaseline ? 'good' : 'bad',
                  },
                  {
                    label: 'top1 前 / 后',
                    value: `${pctOf(summary.baseline_top1)} → ${pctOf(summary.rerank_top1)}`,
                    tone: top1After >= top1Baseline ? 'good' : 'bad',
                  },
                  {
                    label: '重排 p50 / p95',
                    value: `${countOf(summary.rerank_ms_median)} / ${countOf(summary.rerank_ms_p95)}ms`,
                  },
                  {
                    label: '达到接入标准',
                    value: summary.meets_criteria === true ? '是' : '否',
                    state: true,
                    tone: summary.meets_criteria === true ? 'good' : 'bad',
                  },
                ]}
              />
            ) : (
              <DiagStats
                inset
                label="注入评测摘要"
                items={[
                  {
                    label: '注入召回',
                    value: pctOf(summary.recall),
                    tone:
                      Number(summary.recall ?? 0) >= 0.9 ? 'good' : 'warn',
                  },
                  {
                    label: '正常误报',
                    value: `${countOf(summary.false_positives)}/${countOf(summary.benign_total)}`,
                    tone: countOf(summary.false_positives) > 0 ? 'bad' : 'good',
                  },
                  {
                    label: '讨论文档误报',
                    value: `${countOf(summary.discussion_false_positives)}/${countOf(summary.discussion_total)}`,
                  },
                  { label: '单条耗时', value: `${countOf(summary.per_item_ms)}ms` },
                ]}
              />
            )}
          </>
        )}
      </Card>
      {kind === 'rerank' && rerankRows.length > 0 ? (
        <Card
          title="逐题重排结果"
          className="diag-card"
          actions={<span className="diag-count">{rerankRows.length} 条</span>}
        >
          <div className="diag-table">
            <table className="diag-table-inner">
              <colgroup>
                <col />
                <col style={{ width: '88px' }} />
                <col style={{ width: '88px' }} />
                <col style={{ width: '80px' }} />
                <col style={{ width: '96px' }} />
                <col style={{ width: '76px' }} />
              </colgroup>
              <thead>
                <tr>
                  <th>问题</th>
                  <th>RRF 排名</th>
                  <th>重排排名</th>
                  <th>候选数</th>
                  <th>耗时</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {(rerankRows as Record<string, unknown>[])
                  .slice(rerankPage.start, rerankPage.start + rerankPage.pageSize)
                  .map((row, index) => (
                    <tr key={`${textOf(row.id)}-${index}`}>
                      <td>
                        <Ellipsis text={textOf(row.question) || '—'} />
                      </td>
                      <td>{countOf(row.baseline_rank) || '—'}</td>
                      <td>{countOf(row.rerank_rank) || '—'}</td>
                      <td>{countOf(row.candidate_count)}</td>
                      <td className="diag-cell-nowrap">{countOf(row.rerank_ms)}ms</td>
                      <td>
                        <Button size="sm" onClick={() => setRerankDetail(row)}>
                          查看
                        </Button>
                      </td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
          <Pager {...rerankPage.pager} />
        </Card>
      ) : null}
      {kind === 'injection' && injectionSamples.length > 0 ? (
        <Card
          title="样例明细"
          className="diag-card"
          actions={<span className="diag-count">{injectionSamples.length} 条</span>}
        >
          <div className="diag-table">
            <table className="diag-table-inner">
              <colgroup>
                <col style={{ width: '108px' }} />
                <col style={{ width: '88px' }} />
                <col style={{ width: '80px' }} />
                <col />
                <col style={{ width: '76px' }} />
              </colgroup>
              <thead>
                <tr>
                  <th>类型</th>
                  <th>风险</th>
                  <th>分数</th>
                  <th>文本</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {(injectionSamples as Record<string, unknown>[])
                  .slice(samplePage.start, samplePage.start + samplePage.pageSize)
                  .map((row, index) => (
                    <tr key={index}>
                      <td>
                        {INJECTION_KIND_LABEL[textOf(row.kind)] ?? (textOf(row.kind) || '—')}
                      </td>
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
                          {RISK_LABEL[textOf(row.risk)] ?? (textOf(row.risk) || '安全')}
                        </Tag>
                      </td>
                      <td>{Number(row.score ?? 0).toFixed(4)}</td>
                      <td>
                        <Ellipsis text={textOf(row.text) || '—'} />
                      </td>
                      <td>
                        <Button size="sm" onClick={() => setSampleDetail(row)}>
                          查看
                        </Button>
                      </td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
          <Pager {...samplePage.pager} />
        </Card>
      ) : null}
      {view.history.length > 0 ? (
        <Card
          title="历次报告"
          className="diag-card"
          actions={<span className="diag-count">{view.history.length} 份</span>}
        >
          <div className="diag-table">
            <table className="diag-table-inner">
              <colgroup>
                <col style={{ width: '180px' }} />
                <col />
              </colgroup>
              <thead>
                <tr>
                  <th>运行时间</th>
                  <th>摘要</th>
                </tr>
              </thead>
              <tbody>
                {view.history
                  .slice(historyPage.start, historyPage.start + historyPage.pageSize)
                  .map((item) => (
                    <tr key={item.file}>
                      <td>{formatDateTime(textOf(item.meta.ran_at))}</td>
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
      {rerankDetail ? (
        <DetailDialog
          title="重排记录详情"
          onClose={() => setRerankDetail(null)}
          items={[
            { label: '来源 id', value: textOf(rerankDetail.id), copy: textOf(rerankDetail.id), wide: true },
            { label: 'RRF 排名', value: countOf(rerankDetail.baseline_rank) || '—' },
            { label: '重排排名', value: countOf(rerankDetail.rerank_rank) || '—' },
            { label: '候选数', value: countOf(rerankDetail.candidate_count) },
            { label: '耗时', value: `${countOf(rerankDetail.rerank_ms)}ms` },
          ]}
          sections={[
            { label: '问题', text: textOf(rerankDetail.question) },
          ]}
        />
      ) : null}
      {sampleDetail ? (
        <DetailDialog
          title="注入样例详情"
          onClose={() => setSampleDetail(null)}
          items={[
            { label: '标签', value: textOf(sampleDetail.label) || '—', copy: textOf(sampleDetail.label), wide: true },
            {
              label: '类型',
              value:
                INJECTION_KIND_LABEL[textOf(sampleDetail.kind)] ??
                (textOf(sampleDetail.kind) || '—'),
            },
            {
              label: '风险',
              value: (
                <Tag
                  tone={
                    sampleDetail.risk === 'high'
                      ? 'danger'
                      : sampleDetail.risk === 'medium'
                        ? 'warning'
                        : 'info'
                  }
                >
                  {RISK_LABEL[textOf(sampleDetail.risk)] ?? (textOf(sampleDetail.risk) || '安全')}
                </Tag>
              ),
            },
            { label: '分数', value: Number(sampleDetail.score ?? 0).toFixed(4) },
          ]}
          sections={[{ label: '文本', text: textOf(sampleDetail.text) }]}
        />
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
  const [detail, setDetail] = useState<RewriteEvalResult | null>(null)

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
        hint="离线对比各改写策略的 top1 与延迟"
      >
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '评测中…' : '运行改写评测'}
        </Button>
      </DiagHead>
      <DiagStats
        label="查询改写评测摘要"
        items={[
          { label: '题数', value: countOf(view.summary.queries) },
          {
            label: '基线 recall@5 / top1',
            value: `${pctOf(baseline?.recall_at_5)} / ${pctOf(baseline?.top1)}`,
            tone: 'accent',
          },
          {
            label: '定时任务',
            value: view.enabled ? '已开' : '关闭',
            state: true,
            tone: view.enabled ? 'good' : 'bad',
          },
          { label: '每轮题数', value: view.limit },
          {
            label: '策略',
            value: view.modes.map((mode) => REWRITE_MODE_LABEL[mode] ?? mode).join(' / ') || '—',
            text: true,
          },
        ]}
      />
      <DiagMeta>
        运行时间 {formatDateTime(textOf(view.meta.ran_at)) || '—'} · 报告 {view.directory}/latest.json
      </DiagMeta>
      <Card
        title="消融结果"
        className="diag-card"
        actions={<span className="diag-count">{modeNames.length} 种策略</span>}
      >
        {modeNames.length === 0 ? (
          <DiagEmpty
            title="还没有报告"
            hint="运行一次改写评测或执行脚本生成。"
          />
        ) : (
          <div className="diag-table">
            <table className="diag-table-inner">
              <colgroup>
                <col style={{ width: '110px' }} />
                <col style={{ width: '90px' }} />
                <col style={{ width: '90px' }} />
                <col style={{ width: '80px' }} />
                <col style={{ width: '80px' }} />
                <col style={{ width: '130px' }} />
                <col style={{ width: '110px' }} />
                <col style={{ width: '70px' }} />
              </colgroup>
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
                      <td>
                        <span className={`diag-delta ${row.recall_delta >= 0 ? 'good' : 'bad'}`}>
                          {row.recall_delta >= 0 ? '+' : ''}
                          {row.recall_delta.toFixed(3)}
                        </span>
                      </td>
                      <td>{pctOf(row.top1)}</td>
                      <td>
                        <span className={`diag-delta ${row.top1_delta >= 0 ? 'good' : 'bad'}`}>
                          {row.top1_delta >= 0 ? '+' : ''}
                          {row.top1_delta.toFixed(3)}
                        </span>
                      </td>
                      <td className="diag-cell-nowrap">
                        {row.latency_p50_ms} / {row.latency_p95_ms}ms
                      </td>
                      <td>
                        {row.abstain_returned}/{row.abstain_queries}
                      </td>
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
        <Card
          title="逐题结果"
          className="diag-card"
          actions={<span className="diag-count">{view.results.length} 条</span>}
        >
          <div className="diag-table">
            <table className="diag-table-inner">
              <colgroup>
                <col />
                <col style={{ width: '96px' }} />
                {modeNames.map((name) => (
                  <col key={name} style={{ width: '96px' }} />
                ))}
                <col style={{ width: '76px' }} />
              </colgroup>
              <thead>
                <tr>
                  <th>问题</th>
                  <th>基线排名</th>
                  {modeNames.map((name) => (
                    <th key={name}>{REWRITE_MODE_LABEL[name] ?? name}</th>
                  ))}
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {view.results
                  .slice(resultPage.start, resultPage.start + resultPage.pageSize)
                  .map((row, index) => (
                    <tr key={`${row.id}-${index}`}>
                      <td>
                        <Ellipsis text={row.question} />
                      </td>
                      <td>{row.baseline_rank || '—'}</td>
                      {modeNames.map((name) => (
                        <td key={name}>{row.modes[name]?.rank || '—'}</td>
                      ))}
                      <td>
                        <Button size="sm" onClick={() => setDetail(row)}>
                          查看
                        </Button>
                      </td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
          <Pager {...resultPage.pager} />
        </Card>
      ) : null}
      {view.reports.length > 0 ? (
        <Card
          title="历次报告"
          className="diag-card"
          actions={<span className="diag-count">{view.reports.length} 份</span>}
        >
          <div className="diag-table">
            <table className="diag-table-inner">
              <colgroup>
                <col />
              </colgroup>
              <thead>
                <tr>
                  <th>运行时间</th>
                </tr>
              </thead>
              <tbody>
                {view.reports
                  .slice(reportPage.start, reportPage.start + reportPage.pageSize)
                  .map((item) => (
                    <tr key={item.file}>
                      <td>{formatDateTime(textOf(item.meta.ran_at))}</td>
                    </tr>
                  ))}
              </tbody>
            </table>
          </div>
          <Pager {...reportPage.pager} />
        </Card>
      ) : null}
      {detail ? (
        <DetailDialog
          title="改写评测详情"
          onClose={() => setDetail(null)}
          items={[
            { label: '来源 id', value: detail.id, copy: detail.id, wide: true },
            { label: '基线排名', value: detail.baseline_rank || '—' },
            { label: '基线耗时', value: `${detail.baseline_ms}ms` },
            ...modeNames.map((name) => ({
              label: REWRITE_MODE_LABEL[name] ?? name,
              value: detail.modes[name]
                ? `排名 ${detail.modes[name].rank || '—'} · ${detail.modes[name].ms}ms · ${
                    detail.modes[name].rewrite_applied ? '已改写' : '未改写'
                  }`
                : '—',
            })),
          ]}
          sections={[{ label: '问题', text: detail.question }]}
        />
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
  const [detail, setDetail] = useState<BriefCompressEvalItem | null>(null)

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
        hint="校验压缩简报是否保留关键标识"
      >
        <Button
          className="refresh"
          disabled={loading}
          onClick={() => setReloadKey((value) => value + 1)}
        >
          {loading ? '读取中' : '刷新'}
        </Button>
      </DiagHead>
      <DiagStats
        label="简报压缩评测摘要"
        items={[
          {
            label: '压缩开关',
            value: view.enabled ? '已开' : '关闭',
            state: true,
            tone: view.enabled ? 'good' : 'bad',
          },
          { label: '条目', value: countOf(summary.items) },
          { label: '已压缩', value: countOf(summary.compressed_items), tone: 'accent' },
          {
            label: '字数比',
            value:
              typeof summary.compression_ratio === 'number'
                ? `${Math.round(summary.compression_ratio * 1000) / 10}%`
                : '—',
          },
          { label: '关键标识保留', value: pctOf(summary.key_retention) },
          {
            label: '核心槽未变',
            value: summary.core_unchanged === true ? '是' : '否',
            state: true,
            tone: summary.core_unchanged === true ? 'good' : 'bad',
          },
        ]}
      />
      <DiagMeta>
        运行时间 {formatDateTime(textOf(view.meta.ran_at)) || '—'} · 模型 {textOf(view.meta.llm_model) || '—'} · 字数{' '}
        {countOf(summary.total_before_chars)} → {countOf(summary.total_after_chars)} · 耗时{' '}
        {countOf(summary.elapsed_ms)}ms · 回退 {summary.fallback === true ? '是' : '否'} · 报告{' '}
        <code>{view.directory}/latest.json</code>
      </DiagMeta>
      <Card
        title="逐条压缩结果"
        className="diag-card"
        actions={<span className="diag-count">{view.items.length} 条</span>}
      >
        {view.items.length === 0 ? (
          <DiagEmpty
            title="还没有报告"
            hint="运行一次简报压缩评测生成。"
          />
        ) : (
          <>
            <div className="diag-table">
              <table className="diag-table-inner">
                <colgroup>
                  <col style={{ width: '140px' }} />
                  <col style={{ width: '80px' }} />
                  <col style={{ width: '92px' }} />
                  <col />
                  <col style={{ width: '76px' }} />
                </colgroup>
                <thead>
                  <tr>
                    <th>字数变化</th>
                    <th>比例</th>
                    <th>关键标识</th>
                    <th>压缩后</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {view.items
                    .slice(itemPage.start, itemPage.start + itemPage.pageSize)
                    .map((item) => (
                      <tr key={item.id}>
                        <td className="diag-cell-nowrap">
                          {item.before_chars} → {item.after_chars}
                        </td>
                        <td>{Math.round(item.ratio * 1000) / 10}%</td>
                        <td>
                          {item.key_tokens_kept_count}/{item.key_tokens_total}
                        </td>
                        <td>
                          <Ellipsis text={item.after} />
                        </td>
                        <td>
                          <Button size="sm" onClick={() => setDetail(item)}>
                            查看
                          </Button>
                        </td>
                      </tr>
                    ))}
                </tbody>
              </table>
            </div>
            <Pager {...itemPage.pager} />
          </>
        )}
      </Card>
      {detail ? (
        <DetailDialog
          title="简报压缩详情"
          onClose={() => setDetail(null)}
          items={[
            { label: '来源 id', value: detail.id, copy: detail.id, wide: true },
            { label: '分类', value: detail.category || '—' },
            { label: '字数', value: `${detail.before_chars} → ${detail.after_chars}` },
            { label: '压缩比例', value: `${Math.round(detail.ratio * 1000) / 10}%` },
            { label: '关键标识', value: `${detail.key_tokens_kept_count}/${detail.key_tokens_total}` },
            { label: '是否压缩', value: detail.compressed ? '是' : '否' },
          ]}
          sections={[
            { label: '原文', text: detail.before },
            { label: '压缩后', text: detail.after },
            { label: '保留的关键标识', text: detail.key_tokens_kept.join('\n') },
            { label: '全部关键标识', text: detail.key_tokens.join('\n') },
          ]}
        />
      ) : null}
    </div>
  )
}

function categorySuggestionText(item: TagSuggestion): string {
  if (!item.category_suggested) return '—'
  return item.category_before + ' → ' + item.category_suggested
}

function TagSuggestPanel() {
  const { token } = useSession()
  const [view, setView] = useState<TagSuggestView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [busy, setBusy] = useState(false)
  const [detail, setDetail] = useState<TagSuggestion | null>(null)
  const [report, setReport] = useState('')
  const [pending, setPending] = useState<{
    suggestion: TagSuggestion
    decision: 'accepted' | 'dismissed' | 'revoked'
  } | null>(null)

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])
  usePoll(view?.running, refresh)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadTagSuggest(token, controller.signal, report || undefined)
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
    resetKey: report + ':' + textOf(view?.meta?.ran_at),
  })

  async function run() {
    setBusy(true)
    try {
      const next = await startTagSuggest(token)
      setView(next)
      setError(null)
      setNotice(next.text ?? '标签建议已开始')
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
      const next = await decideTagSuggest(
        pending.suggestion.suggestion_id,
        pending.decision,
        token,
        view?.selected_report || undefined,
      )
      setView(next)
      setError(null)
      setNotice(
        pending.decision === 'revoked'
          ? '已撤回并恢复标签与分类。'
          : pending.decision === 'accepted'
            ? next.decided?.applied
              ? '已采纳，标签与分类已更新。'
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
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有标签建议数据。'}</p>

  const meta = view.meta
  return (
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <DiagHead
        title="标签建议"
        hint="补齐标签、纠正错判分类"
      >
        {view.reports.length > 1 ? (
          <label className="diag-select">
            历史报告
            <select value={report} onChange={(event) => setReport(event.target.value)}>
              {view.reports.map((item) => (
                <option key={item.name} value={item.latest ? '' : item.name}>
                  {item.latest ? '最新' : '历史'} · {formatDateTime(item.ran_at)} ·{' '}
                  {item.suggestions} 条
                </option>
              ))}
            </select>
          </label>
        ) : null}
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '生成中…' : '生成标签建议'}
        </Button>
      </DiagHead>
      {view.report_error ? <Banner tone="bad" text={view.report_error} /> : null}
      <DiagStats
        label="标签建议摘要"
        items={[
          { label: '扫描', value: countOf(meta.scanned) },
          { label: '建议', value: countOf(meta.suggested) },
          { label: '无变化', value: countOf(meta.no_change) },
          {
            label: '失败',
            value: countOf(meta.failed),
            tone: countOf(meta.failed) > 0 ? 'warn' : undefined,
          },
        ]}
      />
      <DiagMeta>
        {textOf(meta.ran_at) ? '上次运行 ' + formatDateTime(textOf(meta.ran_at)) + ' · ' : ''}
        每轮最多 {view.limit} 条。
      </DiagMeta>
      <Card
        title="建议"
        className="diag-card"
        actions={<span className="diag-count">{view.suggestions.length} 条</span>}
      >
        {view.suggestions.length === 0 ? (
          <DiagEmpty title="还没有建议" hint="先运行一次任务。" />
        ) : (
          <>
            <div className="diag-table">
              <table className="diag-table-inner">
                <colgroup>
                  <col />
                  <col style={{ width: '26%' }} />
                  <col style={{ width: '150px' }} />
                  <col style={{ width: '22%' }} />
                  <col style={{ width: '88px' }} />
                  <col style={{ width: '200px' }} />
                </colgroup>
                <thead>
                  <tr>
                    <th>记忆</th>
                    <th>建议标签</th>
                    <th>建议分类</th>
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
                          <Ellipsis text={item.text} />
                        </td>
                        <td>
                          {item.tags_suggested.length ? (
                            <Ellipsis text={item.tags_suggested.join('、')} />
                          ) : (
                            <span className="diag-sub">—</span>
                          )}
                        </td>
                        <td>
                          <span className="diag-sub">{categorySuggestionText(item)}</span>
                        </td>
                        <td>
                          <Ellipsis text={item.reason || '—'} />
                        </td>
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
                                ? '已采纳'
                                : item.decision.decision === 'revoked'
                                  ? '已撤回'
                                  : '已忽略'}
                            </Tag>
                          ) : (
                            <span className="diag-sub">待处理</span>
                          )}
                        </td>
                        <td>
                          <div className="row-actions">
                            <Button size="sm" onClick={() => setDetail(item)}>
                              查看
                            </Button>
                            {item.decision?.decision === 'accepted' && item.decision.applied ? (
                              <Button
                                size="sm"
                                disabled={busy}
                                onClick={() => setPending({ suggestion: item, decision: 'revoked' })}
                              >
                                撤回
                              </Button>
                            ) : !item.decision || item.decision.decision === 'revoked' ? (
                              <>
                                <Button
                                  size="sm"
                                  disabled={busy}
                                  onClick={() =>
                                    setPending({ suggestion: item, decision: 'accepted' })
                                  }
                                >
                                  采纳
                                </Button>
                                <Button
                                  size="sm"
                                  disabled={busy}
                                  onClick={() =>
                                    setPending({ suggestion: item, decision: 'dismissed' })
                                  }
                                >
                                  忽略
                                </Button>
                              </>
                            ) : null}
                          </div>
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
      {detail ? (
        <DetailDialog
          title="标签建议详情"
          onClose={() => setDetail(null)}
          items={[
            { label: '记忆 id', value: detail.memory_id, copy: detail.memory_id, wide: true },
            { label: '范围', value: detail.project || detail.scope || '—' },
            { label: '当前标签', value: detail.tags_before.join('、') || '无' },
            { label: '建议标签', value: detail.tags_suggested.join('、') || '无' },
            { label: '当前分类', value: detail.category_before || '—' },
            { label: '建议分类', value: detail.category_suggested || '不改' },
            { label: '耗时', value: detail.elapsed_ms + 'ms' },
            {
              label: '处理状态',
              value: detail.decision
                ? detail.decision.decision === 'accepted'
                  ? '已采纳'
                  : detail.decision.decision === 'revoked'
                    ? '已撤回'
                    : '已忽略'
                : '待处理',
            },
          ]}
          sections={[
            { label: '记忆正文', text: detail.text },
            { label: '理由', text: detail.reason || '—' },
            ...(detail.decision?.decided_at
              ? [{ label: '处理时间', text: formatDateTime(detail.decision.decided_at) }]
              : []),
          ]}
        />
      ) : null}
      {pending ? (
        <ConfirmDialog
          title={
            pending.decision === 'revoked'
              ? '撤回已采纳的建议'
              : pending.decision === 'accepted'
                ? '采纳这条建议'
                : '忽略这条建议'
          }
          body={
            pending.decision === 'revoked'
              ? '会恢复这条记忆采纳前的标签与分类，并保留审计记录。'
              : pending.decision === 'accepted'
                ? '会把 ' +
                  pending.suggestion.memory_id +
                  ' 的标签改为「' +
                  (pending.suggestion.tags_suggested.join('、') || '不变') +
                  '」' +
                  (pending.suggestion.category_suggested
                    ? '，分类改为 ' + pending.suggestion.category_suggested
                    : '') +
                  '。'
                : '只记录忽略，不修改记忆。'
          }
          confirmLabel={
            pending.decision === 'revoked'
              ? '撤回'
              : pending.decision === 'accepted'
                ? '采纳'
                : '忽略'
          }
          danger={pending.decision === 'accepted'}
          busy={busy}
          onConfirm={submit}
          onCancel={() => setPending(null)}
        />
      ) : null}
    </div>
  )
}

const FACT_VERDICT_LABEL: Record<string, string> = {
  grounded: '原文一致',
  supported: '支持',
  partial: '部分支持',
  unsupported: '不支持',
  source_missing: '缺来源',
}

function factVerdictTone(verdict: string): TagTone {
  if (verdict === 'grounded' || verdict === 'supported') return 'success'
  if (verdict === 'partial') return 'warning'
  return 'danger'
}

function FactAuditPanel() {
  const { token } = useSession()
  const [view, setView] = useState<FactAuditView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [busy, setBusy] = useState(false)
  const [detail, setDetail] = useState<FactAuditFinding | null>(null)
  const [report, setReport] = useState('')

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])
  usePoll(view?.running, refresh)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadFactAudit(token, controller.signal, report || undefined)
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

  const findingPage = useLocalPagination({
    total: view?.findings.length ?? 0,
    resetKey: report + ':' + textOf(view?.meta?.ran_at),
  })

  async function run() {
    setBusy(true)
    try {
      const next = await startFactAudit(token)
      setView(next)
      setError(null)
      setNotice(next.text ?? '事实校核已开始')
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  if (error) return <Banner tone="bad" text={error} />
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有事实校验数据。'}</p>

  const meta = view.meta
  return (
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <DiagHead
        title="事实校验"
        hint="核对事实与原文，疑点进审核队列"
      >
        {view.reports.length > 1 ? (
          <label className="diag-select">
            历史报告
            <select value={report} onChange={(event) => setReport(event.target.value)}>
              {view.reports.map((item) => (
                <option key={item.name} value={item.latest ? '' : item.name}>
                  {item.latest ? '最新' : '历史'} · {formatDateTime(item.ran_at)} ·{' '}
                  {item.findings} 条
                </option>
              ))}
            </select>
          </label>
        ) : null}
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '核对中…' : '运行事实校验'}
        </Button>
      </DiagHead>
      {view.report_error ? <Banner tone="bad" text={view.report_error} /> : null}
      <DiagStats
        label="事实校验摘要"
        items={[
          { label: '扫描', value: countOf(meta.scanned) },
          { label: '原文一致', value: countOf(meta.grounded) },
          { label: '模型判定', value: countOf(meta.judged) },
          {
            label: '疑点',
            value: countOf(meta.suspect),
            tone: countOf(meta.suspect) > 0 ? 'warn' : undefined,
          },
          {
            label: '失败',
            value: countOf(meta.failed),
            tone: countOf(meta.failed) > 0 ? 'warn' : undefined,
          },
        ]}
      />
      <DiagMeta>
        {textOf(meta.ran_at) ? '上次运行 ' + formatDateTime(textOf(meta.ran_at)) + ' · ' : ''}
        每轮最多 {view.limit} 条。
      </DiagMeta>
      <Card
        title="疑点事实"
        className="diag-card"
        actions={<span className="diag-count">{view.findings.length} 条</span>}
      >
        {view.findings.length === 0 ? (
          <DiagEmpty title="还没有疑点" hint="先运行一次事实核查。" />
        ) : (
          <>
            <div className="diag-table">
              <table className="diag-table-inner">
                <colgroup>
                  <col />
                  <col style={{ width: '16%' }} />
                  <col style={{ width: '96px' }} />
                  <col style={{ width: '76px' }} />
                  <col style={{ width: '24%' }} />
                  <col style={{ width: '76px' }} />
                </colgroup>
                <thead>
                  <tr>
                    <th>事实</th>
                    <th>来源 id</th>
                    <th>判定</th>
                    <th>分数</th>
                    <th>理由</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {view.findings
                    .slice(findingPage.start, findingPage.start + findingPage.pageSize)
                    .map((item) => (
                      <tr key={item.memory_id}>
                        <td>
                          <Ellipsis text={item.text} />
                        </td>
                        <td>
                          <Ellipsis text={item.source_id || '—'} code />
                        </td>
                        <td>
                          <Tag tone={factVerdictTone(item.verdict)}>
                            {FACT_VERDICT_LABEL[item.verdict] ?? item.verdict}
                          </Tag>
                        </td>
                        <td>{item.score}</td>
                        <td>
                          <Ellipsis text={item.reason || '—'} />
                        </td>
                        <td>
                          <Button size="sm" onClick={() => setDetail(item)}>
                            查看
                          </Button>
                        </td>
                      </tr>
                    ))}
                </tbody>
              </table>
            </div>
            <Pager {...findingPage.pager} />
          </>
        )}
      </Card>
      {detail ? (
        <DetailDialog
          title="事实校验详情"
          onClose={() => setDetail(null)}
          items={[
            { label: '记忆 id', value: detail.memory_id, copy: detail.memory_id, wide: true },
            { label: '来源 id', value: detail.source_id || '—', copy: detail.source_id || undefined, wide: true },
            { label: '范围', value: detail.project || detail.scope || '—' },
            {
              label: '判定',
              value: FACT_VERDICT_LABEL[detail.verdict] ?? detail.verdict,
            },
            { label: '分数', value: String(detail.score) },
            { label: '处理', value: detail.queued ? '已进审核队列' : '未入队' },
          ]}
          sections={[
            { label: '待核对事实', text: detail.text },
            { label: '来源原文', text: detail.source_text || '—' },
            { label: '理由', text: detail.reason || '—' },
          ]}
        />
      ) : null}
    </div>
  )
}

function tuningParamsText(params: Record<string, number> | undefined): string {
  const entries = Object.entries(params ?? {})
  if (!entries.length) return '当前值'
  return entries.map(([key, value]) => key + '=' + value).join('、')
}

function TuningSuggestPanel() {
  const { token } = useSession()
  const [view, setView] = useState<TuningSuggestView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [busy, setBusy] = useState(false)
  const [report, setReport] = useState('')
  const [confirm, setConfirm] = useState<
    { kind: 'apply'; name: string } | { kind: 'revert' } | null
  >(null)

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])
  usePoll(view?.running, refresh)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadTuningSuggest(token, controller.signal, report || undefined)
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

  async function run() {
    setBusy(true)
    try {
      const next = await startTuningSuggest(token)
      setView(next)
      setError(null)
      setNotice(next.text ?? '参数调优已开始')
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  async function submit() {
    if (!confirm) return
    setBusy(true)
    try {
      const next =
        confirm.kind === 'apply'
          ? await applyTuningSuggest(token, confirm.name, view?.selected_report || undefined)
          : await revertTuningSuggest(token)
      setView(next)
      setError(null)
      setNotice(
        confirm.kind === 'apply' ? '已应用候选参数并热生效。' : '已回滚到应用前的参数。',
      )
      setConfirm(null)
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  if (error) return <Banner tone="bad" text={error} />
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有参数调优数据。'}</p>

  const meta = view.meta
  const baseline = view.baseline
  const recommendation = view.recommendation
  const rows: TuningRow[] = [...(baseline ? [baseline] : []), ...view.candidates]
  const applied = view.applied && view.applied.outcome === 'applied' ? view.applied : null

  return (
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <DiagHead
        title="参数调优"
        hint="离线扫描 RRF / MMR / 弃答参数"
      >
        {view.reports.length > 1 ? (
          <label className="diag-select">
            历史报告
            <select value={report} onChange={(event) => setReport(event.target.value)}>
              {view.reports.map((item) => (
                <option key={item.name} value={item.latest ? '' : item.name}>
                  {item.latest ? '最新' : '历史'} · {formatDateTime(item.ran_at)} ·{' '}
                  {item.candidates} 组
                </option>
              ))}
            </select>
          </label>
        ) : null}
        {applied ? (
          <Button disabled={busy || view.running} onClick={() => setConfirm({ kind: 'revert' })}>
            回滚
          </Button>
        ) : null}
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '扫描中…' : '运行参数调优'}
        </Button>
      </DiagHead>
      {view.report_error ? <Banner tone="bad" text={view.report_error} /> : null}
      <DiagStats
        label="参数调优摘要"
        items={[
          { label: '题数', value: countOf(meta.questions) },
          { label: '候选', value: countOf(meta.candidates) },
          { label: '基线 recall@5', value: baseline ? baseline.recall_at_5 : '—' },
          { label: '基线 top1', value: baseline ? baseline.top1 : '—' },
          {
            label: '推荐',
            value: recommendation ? recommendation.name : '无',
            text: true,
          },
          {
            label: '失败',
            value: countOf(meta.failed),
            tone: countOf(meta.failed) > 0 ? 'warn' : undefined,
          },
        ]}
      />
      <DiagMeta>
        {textOf(meta.ran_at) ? '上次运行 ' + formatDateTime(textOf(meta.ran_at)) + ' · ' : ''}
        每轮最多 {view.limit} 组。
        {view.reason ? ' ' + view.reason + '。' : ''}
        {applied
          ? ' 已应用：' +
            applied.name +
            '（' +
            tuningParamsText(applied.params) +
            '，' +
            formatDateTime(applied.applied_at) +
            '），可回滚。'
          : ''}
      </DiagMeta>
      {view.regressions.length > 0 ? (
        <Banner tone="bad" text={'基线相对上次报告出现回归问题 ' + view.regressions.length + ' 项，已告警。'} />
      ) : null}
      <Card
        title="候选配置"
        className="diag-card"
        actions={<span className="diag-count">{view.candidates.length} 组</span>}
      >
        {rows.length === 0 ? (
          <DiagEmpty title="还没有候选" hint="先运行一次参数扫描。" />
        ) : (
          <div className="diag-table">
            <table className="diag-table-inner">
              <colgroup>
                <col />
                <col style={{ width: '26%' }} />
                <col style={{ width: '92px' }} />
                <col style={{ width: '76px' }} />
                <col style={{ width: '84px' }} />
                <col style={{ width: '86px' }} />
                <col style={{ width: '80px' }} />
              </colgroup>
              <thead>
                <tr>
                  <th>配置</th>
                  <th>参数</th>
                  <th>recall@5</th>
                  <th>top1</th>
                  <th>p99</th>
                  <th>状态</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => {
                  const isBaseline = row.name === 'baseline'
                  const isRecommended = recommendation?.name === row.name
                  return (
                    <tr key={row.name}>
                      <td>
                        <Ellipsis text={row.name} code />
                      </td>
                      <td>
                        <Ellipsis text={tuningParamsText(row.params)} />
                      </td>
                      <td>{row.recall_at_5}</td>
                      <td>{row.top1}</td>
                      <td>{row.p99_ms}ms</td>
                      <td>
                        {isBaseline ? (
                          <Tag tone="info">基线</Tag>
                        ) : isRecommended ? (
                          <Tag tone="success">推荐</Tag>
                        ) : (
                          <span className="diag-sub">候选</span>
                        )}
                      </td>
                      <td>
                        {isRecommended ? (
                          <Button
                            size="sm"
                            disabled={busy || view.running}
                            onClick={() => setConfirm({ kind: 'apply', name: row.name })}
                          >
                            应用
                          </Button>
                        ) : (
                          <span className="diag-sub">—</span>
                        )}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </Card>
      {confirm ? (
        <ConfirmDialog
          title={confirm.kind === 'apply' ? '应用候选参数' : '回滚检索参数'}
          body={
            confirm.kind === 'apply'
              ? '会把候选「' + confirm.name + '」写入检索调参配置并热生效，可随后回滚。'
              : '会恢复应用前保存的检索参数并热生效。'
          }
          confirmLabel={confirm.kind === 'apply' ? '应用' : '回滚'}
          danger={confirm.kind === 'apply'}
          busy={busy}
          onConfirm={submit}
          onCancel={() => setConfirm(null)}
        />
      ) : null}
    </div>
  )
}

function GapQuestionsPanel() {
  const { token } = useSession()
  const [view, setView] = useState<GapQuestionsView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [busy, setBusy] = useState(false)
  const [detail, setDetail] = useState<GapQuestionItem | null>(null)
  const [report, setReport] = useState('')

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])
  usePoll(view?.running, refresh)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadGapQuestions(token, controller.signal, report || undefined)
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

  const questionPage = useLocalPagination({
    total: view?.questions.length ?? 0,
    resetKey: report + ':' + textOf(view?.meta?.ran_at),
  })

  async function run() {
    setBusy(true)
    try {
      const next = await startGapQuestions(token)
      setView(next)
      setError(null)
      setNotice(next.text ?? '缺口提问已开始')
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  if (error) return <Banner tone="bad" text={error} />
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有缺口提问数据。'}</p>

  const meta = view.meta
  return (
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <DiagHead
        title="缺口提问"
        hint="把缺口聚类转成用户提问清单"
      >
        {view.reports.length > 1 ? (
          <label className="diag-select">
            历史报告
            <select value={report} onChange={(event) => setReport(event.target.value)}>
              {view.reports.map((item) => (
                <option key={item.name} value={item.latest ? '' : item.name}>
                  {item.latest ? '最新' : '历史'} · {formatDateTime(item.ran_at)} ·{' '}
                  {item.questions} 条
                </option>
              ))}
            </select>
          </label>
        ) : null}
        {view.export ? <CopyButton text={view.export} label="复制清单" /> : null}
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '生成中…' : '生成提问清单'}
        </Button>
      </DiagHead>
      {view.report_error ? <Banner tone="bad" text={view.report_error} /> : null}
      <DiagStats
        label="缺口提问摘要"
        items={[
          { label: '簇', value: countOf(meta.clusters) },
          { label: '问题', value: countOf(meta.questions) },
          {
            label: '回退',
            value: countOf(meta.failed),
            tone: countOf(meta.failed) > 0 ? 'warn' : undefined,
          },
        ]}
      />
      <DiagMeta>
        {textOf(meta.ran_at) ? '上次运行 ' + formatDateTime(textOf(meta.ran_at)) + ' · ' : ''}
        每轮最多 {view.limit} 个簇。
      </DiagMeta>
      <Card
        title="待补充问题"
        className="diag-card"
        actions={<span className="diag-count">{view.questions.length} 条</span>}
      >
        {view.questions.length === 0 ? (
          <DiagEmpty title="还没有问题" hint="先生成缺口聚类。" />
        ) : (
          <>
            <div className="diag-table">
              <table className="diag-table-inner">
                <colgroup>
                  <col />
                  <col style={{ width: '18%' }} />
                  <col style={{ width: '14%' }} />
                  <col style={{ width: '84px' }} />
                  <col style={{ width: '22%' }} />
                  <col style={{ width: '76px' }} />
                </colgroup>
                <thead>
                  <tr>
                    <th>问题</th>
                    <th>主题</th>
                    <th>缺口 id</th>
                    <th>来源</th>
                    <th>理由</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {view.questions
                    .slice(questionPage.start, questionPage.start + questionPage.pageSize)
                    .map((item) => (
                      <tr key={item.question_id}>
                        <td>
                          <Ellipsis text={item.question} />
                        </td>
                        <td>
                          <Ellipsis text={item.label} />
                        </td>
                        <td>
                          <Ellipsis text={item.gap_ids.join(',') || '—'} code />
                        </td>
                        <td>
                          <span className="diag-sub">{item.source}</span>
                        </td>
                        <td>
                          <Ellipsis text={item.reason || '—'} />
                        </td>
                        <td>
                          <Button size="sm" onClick={() => setDetail(item)}>
                            查看
                          </Button>
                        </td>
                      </tr>
                    ))}
                </tbody>
              </table>
            </div>
            <Pager {...questionPage.pager} />
          </>
        )}
      </Card>
      {detail ? (
        <DetailDialog
          title="缺口提问详情"
          onClose={() => setDetail(null)}
          items={[
            { label: '问题 id', value: detail.question_id, copy: detail.question_id, wide: true },
            { label: '主题', value: detail.label },
            { label: '缺口 id', value: detail.gap_ids.join(',') || '—', wide: true },
            { label: '来源', value: detail.source },
          ]}
          sections={[
            { label: '问题', text: detail.question },
            { label: '代表查询', text: detail.queries.join('\n') || '—' },
            { label: '补充建议', text: detail.suggestion || '—' },
            { label: '理由', text: detail.reason || '—' },
          ]}
        />
      ) : null}
    </div>
  )
}

function CrossScopePanel() {
  const { token } = useSession()
  const [view, setView] = useState<CrossScopeView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [busy, setBusy] = useState(false)
  const [detail, setDetail] = useState<CrossScopeSuggestion | null>(null)
  const [report, setReport] = useState('')
  const [pending, setPending] = useState<{
    suggestion: CrossScopeSuggestion
    decision: 'accepted' | 'dismissed' | 'revoked'
  } | null>(null)

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])
  usePoll(view?.running, refresh)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadCrossScope(token, controller.signal, report || undefined)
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
    resetKey: report + ':' + textOf(view?.meta?.ran_at),
  })

  async function run() {
    setBusy(true)
    try {
      const next = await startCrossScope(token)
      setView(next)
      setError(null)
      setNotice(next.text ?? '跨项目迁移建议已开始')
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
      const next = await decideCrossScope(
        pending.suggestion.suggestion_id,
        pending.decision,
        token,
        view?.selected_report || undefined,
      )
      setView(next)
      setError(null)
      setNotice(
        pending.decision === 'revoked'
          ? '已撤回并删除目标项目里的候选记忆。'
          : pending.decision === 'accepted'
            ? next.decided?.applied
              ? '已采纳，候选记忆已写入目标项目 staging 并进入审核队列。'
              : '已记录确认，未写入目标项目。'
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
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有跨项目迁移数据。'}</p>

  const meta = view.meta
  return (
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <DiagHead
        title="跨项目迁移"
        hint="跨项目相似经验，采纳后进审核队列"
      >
        {view.reports.length > 1 ? (
          <label className="diag-select">
            历史报告
            <select value={report} onChange={(event) => setReport(event.target.value)}>
              {view.reports.map((item) => (
                <option key={item.name} value={item.latest ? '' : item.name}>
                  {item.latest ? '最新' : '历史'} · {formatDateTime(item.ran_at)} ·{' '}
                  {item.suggestions} 条
                </option>
              ))}
            </select>
          </label>
        ) : null}
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '生成中…' : '生成迁移建议'}
        </Button>
      </DiagHead>
      {view.report_error ? <Banner tone="bad" text={view.report_error} /> : null}
      <DiagStats
        label="跨项目迁移摘要"
        items={[
          { label: '扫描', value: countOf(meta.scanned) },
          { label: '候选', value: countOf(meta.candidates) },
          { label: '建议', value: countOf(meta.suggested) },
          { label: '忽略', value: countOf(meta.ignored) },
          {
            label: '失败',
            value: countOf(meta.failed),
            tone: countOf(meta.failed) > 0 ? 'warn' : undefined,
          },
        ]}
      />
      <DiagMeta>
        {textOf(meta.ran_at) ? '上次运行 ' + formatDateTime(textOf(meta.ran_at)) + ' · ' : ''}
        每轮最多 {view.limit} 条。
      </DiagMeta>
      <Card
        title="迁移建议"
        className="diag-card"
        actions={<span className="diag-count">{view.suggestions.length} 条</span>}
      >
        {view.suggestions.length === 0 ? (
          <DiagEmpty title="还没有建议" hint="先运行一次任务。" />
        ) : (
          <>
            <div className="diag-table">
              <table className="diag-table-inner">
                <colgroup>
                  <col />
                  <col style={{ width: '200px' }} />
                  <col style={{ width: '16%' }} />
                  <col style={{ width: '64px' }} />
                  <col style={{ width: '20%' }} />
                  <col style={{ width: '84px' }} />
                  <col style={{ width: '190px' }} />
                </colgroup>
                <thead>
                  <tr>
                    <th>经验</th>
                    <th>来源 → 目标</th>
                    <th>共享标签</th>
                    <th>分数</th>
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
                          <Ellipsis text={item.source_text} />
                        </td>
                        <td>
                          <Ellipsis text={item.source_project + ' → ' + item.target_project} />
                        </td>
                        <td>
                          <Ellipsis text={item.shared_tags.join('、') || '—'} />
                        </td>
                        <td>{item.score}</td>
                        <td>
                          <Ellipsis text={item.reason || '—'} />
                        </td>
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
                                ? '已采纳'
                                : item.decision.decision === 'revoked'
                                  ? '已撤回'
                                  : '已忽略'}
                            </Tag>
                          ) : (
                            <span className="diag-sub">待处理</span>
                          )}
                        </td>
                        <td>
                          <div className="row-actions">
                            <Button size="sm" onClick={() => setDetail(item)}>
                              查看
                            </Button>
                            {item.decision?.decision === 'accepted' && item.decision.applied ? (
                              <Button
                                size="sm"
                                disabled={busy}
                                onClick={() => setPending({ suggestion: item, decision: 'revoked' })}
                              >
                                撤回
                              </Button>
                            ) : !item.decision || item.decision.decision === 'revoked' ? (
                              <>
                                <Button
                                  size="sm"
                                  disabled={busy}
                                  onClick={() =>
                                    setPending({ suggestion: item, decision: 'accepted' })
                                  }
                                >
                                  采纳
                                </Button>
                                <Button
                                  size="sm"
                                  disabled={busy}
                                  onClick={() =>
                                    setPending({ suggestion: item, decision: 'dismissed' })
                                  }
                                >
                                  忽略
                                </Button>
                              </>
                            ) : null}
                          </div>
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
      {detail ? (
        <DetailDialog
          title="跨项目迁移详情"
          onClose={() => setDetail(null)}
          items={[
            { label: '建议 id', value: detail.suggestion_id, copy: detail.suggestion_id, wide: true },
            { label: '来源记忆', value: detail.source_id, copy: detail.source_id, wide: true },
            { label: '来源项目', value: detail.source_project || '—' },
            { label: '目标项目', value: detail.target_project || '—' },
            { label: '来源分类', value: detail.source_category || '—' },
            { label: '共享标签', value: detail.shared_tags.join('、') || '—', wide: true },
            { label: '相似度分数', value: String(detail.score) },
            { label: '锚点记忆', value: detail.anchor_id, copy: detail.anchor_id, wide: true },
            {
              label: '处理状态',
              value: detail.decision
                ? detail.decision.decision === 'accepted'
                  ? '已采纳'
                  : detail.decision.decision === 'revoked'
                    ? '已撤回'
                    : '已忽略'
                : '待处理',
            },
          ]}
          sections={[
            { label: '来源经验', text: detail.source_text },
            { label: '目标项目锚点记忆', text: detail.anchor_text || '—' },
            { label: '理由', text: detail.reason || '—' },
          ]}
        />
      ) : null}
      {pending ? (
        <ConfirmDialog
          title={
            pending.decision === 'revoked'
              ? '撤回已采纳的迁移建议'
              : pending.decision === 'accepted'
                ? '采纳这条迁移建议'
                : '忽略这条迁移建议'
          }
          body={
            pending.decision === 'revoked'
              ? '会删除目标项目里生成的候选记忆（若已确认则需到记忆管理处理）。'
              : pending.decision === 'accepted'
                ? '会把这条经验写入目标项目「' +
                  pending.suggestion.target_project +
                  '」的 staging 并进入审核队列，再按审核流程采纳或驳回。'
                : '只记录忽略，不修改记忆。'
          }
          confirmLabel={
            pending.decision === 'revoked'
              ? '撤回'
              : pending.decision === 'accepted'
                ? '采纳'
                : '忽略'
          }
          danger={pending.decision === 'accepted'}
          busy={busy}
          onConfirm={submit}
          onCancel={() => setPending(null)}
        />
      ) : null}
    </div>
  )
}

function AiDecisionPanel() {
  const { token } = useSession()
  const [view, setView] = useState<AiDecisionView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [busy, setBusy] = useState(false)
  const [detail, setDetail] = useState<AiDecisionItem | null>(null)
  const [report, setReport] = useState('')

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])
  usePoll(view?.running, refresh)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadAiDecision(token, controller.signal, report || undefined)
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

  const itemPage = useLocalPagination({
    total: view?.items.length ?? 0,
    resetKey: report + ':' + textOf(view?.meta?.ran_at),
  })

  async function run() {
    setBusy(true)
    try {
      const next = await startAiDecision(token)
      setView(next)
      setError(null)
      setNotice(next.text ?? 'AI 决策汇总已开始')
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  if (error) return <Banner tone="bad" text={error} />
  if (!view) return <p className="empty">{loading ? '正在读取…' : '还没有 AI 决策汇总。'}</p>

  const meta = view.meta
  return (
    <div className="diag-panel">
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <DiagHead
        title="AI 决策汇总"
        hint="汇总各诊断报告与待复核项"
      >
        {view.reports.length > 1 ? (
          <label className="diag-select">
            历史报告
            <select value={report} onChange={(event) => setReport(event.target.value)}>
              {view.reports.map((item) => (
                <option key={item.name} value={item.latest ? '' : item.name}>
                  {item.latest ? '最新' : '历史'} · {formatDateTime(item.ran_at)} · {item.items ?? 0}{' '}
                  条
                </option>
              ))}
            </select>
          </label>
        ) : null}
        <Button variant="primary" disabled={busy || view.running} onClick={run}>
          {view.running ? '汇总中…' : '立即汇总'}
        </Button>
      </DiagHead>
      {view.report_error ? <Banner tone="bad" text={view.report_error} /> : null}
      <DiagStats
        label="AI 决策汇总摘要"
        items={[
          { label: '条目', value: countOf(meta.items) },
          { label: '自动处理', value: countOf(meta.applied) },
          {
            label: '待复核',
            value: countOf(meta.held),
            tone: countOf(meta.held) > 0 ? 'warn' : undefined,
          },
        ]}
      />
      <DiagMeta>
        {textOf(meta.ran_at) ? '上次运行 ' + formatDateTime(textOf(meta.ran_at)) + ' · ' : ''}
        置信度门槛 {typeof meta.threshold === 'number' ? meta.threshold : '—'}。
      </DiagMeta>
      <Card
        title="待复核清单"
        className="diag-card"
        actions={<span className="diag-count">{view.items.length} 条</span>}
      >
        {view.items.length === 0 ? (
          <DiagEmpty title="还没有汇总" hint="点「立即汇总」或开定时任务。" />
        ) : (
          <>
            <div className="diag-table">
              <table className="diag-table-inner">
                <colgroup>
                  <col style={{ width: '14%' }} />
                  <col style={{ width: '12%' }} />
                  <col style={{ width: '10%' }} />
                  <col style={{ width: '10%' }} />
                  <col />
                  <col style={{ width: '76px' }} />
                </colgroup>
                <thead>
                  <tr>
                    <th>来源</th>
                    <th>动作</th>
                    <th>影响</th>
                    <th>置信度</th>
                    <th>理由</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {view.items.slice(itemPage.start, itemPage.start + itemPage.pageSize).map((item) => (
                    <tr key={item.item_id}>
                      <td>
                        <Ellipsis text={item.source} />
                      </td>
                      <td>
                        <Ellipsis text={item.action} />
                      </td>
                      <td>
                        <Tag tone={item.impact === 'high' ? 'warning' : 'info'}>
                          {item.impact === 'high' ? '高影响' : '低影响'}
                        </Tag>
                      </td>
                      <td>{item.confidence == null ? '—' : item.confidence}</td>
                      <td>
                        <Ellipsis text={item.reason || (item.applied ? '已自动处理' : '待复核')} />
                      </td>
                      <td>
                        <Button size="sm" onClick={() => setDetail(item)}>
                          查看
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <Pager {...itemPage.pager} />
          </>
        )}
      </Card>
      {detail ? (
        <DetailDialog
          title="决策明细"
          items={[
            { label: '来源', value: detail.source },
            { label: '源 id', value: detail.source_id, copy: detail.source_id },
            { label: '动作', value: detail.action },
            { label: '影响', value: detail.impact === 'high' ? '高影响' : '低影响' },
            { label: '置信度', value: detail.confidence == null ? '—' : String(detail.confidence) },
            { label: '记忆 id', value: detail.memory_ids.join(', ') || '—', wide: true },
            { label: '源报告', value: detail.report, wide: true },
            { label: '状态', value: detail.applied ? '已自动处理' : '待复核' },
          ]}
          sections={[{ label: '理由', text: detail.reason }]}
          onClose={() => setDetail(null)}
        />
      ) : null}
    </div>
  )
}

export function DiagnosticsPage() {
  const { params, setQuery } = useRoute()
  const tab = readEnum(params, 'tab', VALUES, 'answer')
  return (
    <div className="page page-tabs diag-page">
      <DiagTabs
        value={tab}
        onChange={(next) => setQuery({ tab: next === 'answer' ? null : next })}
      />
      {tab === 'answer' ? <AnswerPanel /> : null}
      {tab === 'diagnosis' ? <DiagnosisPanel /> : null}
      {tab === 'gaps' ? <GapPanel /> : null}
      {tab === 'gap-questions' ? <GapQuestionsPanel /> : null}
      {tab === 'conflicts' ? <ConflictPanel /> : null}
      {tab === 'cross-scope' ? <CrossScopePanel /> : null}
      {tab === 'ai-decision' ? <AiDecisionPanel /> : null}
      {tab === 'tags' ? <TagSuggestPanel /> : null}
      {tab === 'fact-audit' ? <FactAuditPanel /> : null}
      {tab === 'tuning' ? <TuningSuggestPanel /> : null}
      {tab === 'injections' ? <InjectionPanel /> : null}
      {tab === 'rerank-eval' ? <OnnxEvalPanel kind="rerank" /> : null}
      {tab === 'injection-eval' ? <OnnxEvalPanel kind="injection" /> : null}
      {tab === 'rewrite-eval' ? <RewriteEvalPanel /> : null}
      {tab === 'brief-compress' ? <BriefCompressPanel /> : null}
    </div>
  )
}