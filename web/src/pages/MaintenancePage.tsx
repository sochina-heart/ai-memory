import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import {
  ApiError,
  errorText,
  isAbort,
  loadBackupHistory,
  loadBackupRecord,
  postTool,
  type WriteTool,
} from '../api.ts'
import { Banner } from '../components/Banner.tsx'
import { ConfirmDialog } from '../components/ConfirmDialog.tsx'
import { Pager } from '../components/Pager.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Modal } from '../components/ui/Modal.tsx'
import { SearchInput } from '../components/ui/SearchInput.tsx'
import { Select } from '../components/ui/Select.tsx'
import { Tag } from '../components/ui/Tag.tsx'
import { PAGE_SIZE_DEFAULT } from '../constants.ts'
import { useDictionaries } from '../dictionaries.tsx'
import { dayEndUtc, dayStartUtc, formatStamp, isDay, plainFileName, summarizeWrite } from '../format.ts'
import { useSession } from '../session.tsx'
import type { BackupDetail, BackupHistory } from '../types.ts'

type CardId =
  | 'memory_backup'
  | 'memory_backup_graphiti'
  | 'memory_backup_qdrant'
  | 'memory_backup_state'
  | 'memory_backup_restore'
  | 'memory_backup_restore_all'
  | 'memory_restore'
  | 'memory_export'
  | 'memory_import'

type Pending = {
  tool: CardId
  title: string
  body: string
  danger?: boolean
  payload: Record<string, unknown>
}

const SLOW = new Set<WriteTool>([
  'memory_backup',
  'memory_backup_graphiti',
  'memory_backup_qdrant',
  'memory_backup_state',
  'memory_backup_restore',
  'memory_backup_restore_all',
  'memory_restore',
  'memory_export',
  'memory_import',
])

type HistoryFilters = {
  keyword: string
  result: '' | 'true' | 'false'
  reason: string
  target: string
  from: string
  to: string
}

const EMPTY_HISTORY_FILTERS: HistoryFilters = {
  keyword: '',
  result: '',
  reason: '',
  target: '',
  from: '',
  to: '',
}

function sizeText(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '—'
  if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(2)} MiB`
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KiB`
  return `${bytes} B`
}

function MaintIcon({ kind }: { kind: 'backup' | 'restore' | 'export' | 'import' }) {
  const paths: Record<typeof kind, ReactNode> = {
    backup: (
      <>
        <ellipse cx="12" cy="5" rx="8" ry="3" />
        <path d="M4 5v14c0 1.7 3.6 3 8 3s8-1.3 8-3V5" />
        <path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3" />
      </>
    ),
    restore: (
      <>
        <path d="M3.5 11a8.5 8.5 0 1 1 2.6 6.1" />
        <path d="M3 4.5V11h6.5" />
      </>
    ),
    export: (
      <>
        <path d="M12 16V4" />
        <path d="m7 9 5-5 5 5" />
        <path d="M4 15v4h16v-4" />
      </>
    ),
    import: (
      <>
        <path d="M12 4v12" />
        <path d="m7 11 5 5 5-5" />
        <path d="M4 19h16" />
      </>
    ),
  }

  return (
    <span className="maint-card-icon" aria-hidden="true">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">
        {paths[kind]}
      </svg>
    </span>
  )
}

function durationText(start: string, end: string): string {
  const from = new Date(start).getTime()
  const to = new Date(end).getTime()
  if (Number.isNaN(from) || Number.isNaN(to) || to < from) return '—'
  const seconds = (to - from) / 1000
  if (seconds < 1) return `${Math.round(seconds * 1000)} 毫秒`
  return `${seconds.toFixed(seconds < 10 ? 1 : 0)} 秒`
}

export function MaintenancePage() {
  const { token, health, healthError, refreshHealth } = useSession()
  const { label, items } = useDictionaries()
  const [restoreName, setRestoreName] = useState('')
  const [restoreKind, setRestoreKind] = useState('memory')
  const [exportName, setExportName] = useState('')
  const [importName, setImportName] = useState('')
  const [formError, setFormError] = useState<string | null>(null)
  const [pending, setPending] = useState<Pending | null>(null)
  const [busy, setBusy] = useState(false)
  const [results, setResults] = useState<Partial<Record<CardId, { tone: 'neutral' | 'bad'; text: string }>>>({})
  const [history, setHistory] = useState<BackupHistory | null>(null)
  const [historyError, setHistoryError] = useState<string | null>(null)
  const [historyLoading, setHistoryLoading] = useState(false)
  const [historyPage, setHistoryPage] = useState(1)
  const [historyPageSize, setHistoryPageSize] = useState(PAGE_SIZE_DEFAULT)
  const [historyFilters, setHistoryFilters] = useState<HistoryFilters>(EMPTY_HISTORY_FILTERS)
  const [historyDraft, setHistoryDraft] = useState<HistoryFilters>(EMPTY_HISTORY_FILTERS)
  const [historyReload, setHistoryReload] = useState(0)
  const [detailId, setDetailId] = useState<number | null>(null)
  const [detail, setDetail] = useState<BackupDetail | null>(null)
  const [detailError, setDetailError] = useState<string | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const skipDraftEffect = useRef(true)

  function updateHistoryDraft(patch: Partial<HistoryFilters>) {
    setHistoryDraft((current) => ({ ...current, ...patch }))
  }

  const commitHistoryFilters = useCallback(() => {
    setHistoryFilters(historyDraft)
    setHistoryPage(1)
  }, [historyDraft])

  function resetHistoryFilters() {
    setHistoryDraft(EMPTY_HISTORY_FILTERS)
    setHistoryFilters(EMPTY_HISTORY_FILTERS)
    setHistoryPage(1)
  }

  useEffect(() => {
    if (skipDraftEffect.current) {
      skipDraftEffect.current = false
      return
    }
    const timer = window.setTimeout(commitHistoryFilters, 300)
    return () => window.clearTimeout(timer)
  }, [historyDraft, commitHistoryFilters])

  useEffect(() => {
    const controller = new AbortController()
    setHistoryLoading(true)
    const keyword = historyFilters.keyword.trim()
    loadBackupHistory(
      historyPage,
      historyPageSize,
      {
        keyword,
        ok: historyFilters.result === '' ? undefined : historyFilters.result === 'true',
        reason: historyFilters.reason,
        target: historyFilters.target,
        startedAfter: isDay(historyFilters.from) ? dayStartUtc(historyFilters.from) : undefined,
        startedBefore: isDay(historyFilters.to) ? dayEndUtc(historyFilters.to) : undefined,
      },
      token,
      controller.signal,
    )
      .then((next) => {
        setHistory(next)
        setHistoryError(null)
      })
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setHistoryError(errorText(reason))
      })
      .finally(() => {
        if (!controller.signal.aborted) setHistoryLoading(false)
      })
    return () => controller.abort()
  }, [token, historyPage, historyPageSize, historyFilters, historyReload])

  useEffect(() => {
    if (detailId === null) {
      setDetail(null)
      setDetailError(null)
      return
    }
    const controller = new AbortController()
    setDetail(null)
    setDetailError(null)
    setDetailLoading(true)
    loadBackupRecord(detailId, token, controller.signal)
      .then((next) => setDetail(next.record))
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setDetailError(errorText(reason))
      })
      .finally(() => {
        if (!controller.signal.aborted) setDetailLoading(false)
      })
    return () => controller.abort()
  }, [detailId, token])

  function ask(next: Pending) {
    setFormError(null)
    setPending(next)
  }

  function fileOrNull(value: string): string | null {
    const name = plainFileName(value)
    if (value.trim() && !name) {
      setFormError('只填写 data/exports/ 或归档目录里的文件名，不能写路径。')
      return null
    }
    setFormError(null)
    return name
  }

  async function run() {
    if (!pending) return
    setBusy(true)
    const current = pending
    try {
      const payload = await postTool(current.tool, current.payload, token)
      setResults((items) => ({ ...items, [current.tool]: { tone: 'neutral', text: summarizeWrite(payload) } }))
      refreshHealth()
    } catch (reason) {
      if (!isAbort(reason)) {
        const timedOut = reason instanceof ApiError && reason.timedOut
        const text =
          timedOut && SLOW.has(current.tool)
            ? '请求超时。服务可能仍在处理，页面不会自动重试。先到服务健康看上次备份，再决定要不要重做。'
            : errorText(reason)
        setResults((items) => ({ ...items, [current.tool]: { tone: 'bad', text } }))
      }
    } finally {
      setBusy(false)
      setPending(null)
      if (
        current.tool === 'memory_backup' ||
        current.tool === 'memory_backup_graphiti' ||
        current.tool === 'memory_backup_qdrant' ||
        current.tool === 'memory_backup_state'
      ) {
        setHistoryPage(1)
        setHistoryReload((value) => value + 1)
      }
    }
  }

  const historyFiltered = Object.values(historyFilters).some(Boolean)

  return (
    <div className="page">
      {healthError ? <Banner tone="bad" text={healthError} /> : null}
      {formError ? <Banner tone="bad" text={formError} /> : null}
      <section className="maint maint-four" aria-label="数据操作">
        <article className="card maint-card maint-card--backup">
          <div className="maint-card-head">
            <MaintIcon kind="backup" />
            <div>
              <h2>立即备份</h2>
            </div>
          </div>
          <p
            className={`maint-card-status ${
              health?.backup_last_ok ? 'is-ok' : health ? 'is-idle' : 'is-unknown'
            }`}
          >
            上次成功备份
            <b>
              {health?.backup_last_ok
                ? formatStamp(health.backup_last_ok)
                : health
                  ? '尚未成功'
                  : '未读取'}
            </b>
          </p>
          {results.memory_backup ? (
            <Banner tone={results.memory_backup.tone} text={results.memory_backup.text} />
          ) : null}
          <Button
            variant="primary"
            className="maint-action"
            disabled={busy}
            onClick={() =>
              ask({
                tool: 'memory_backup',
                title: '立即备份',
                payload: {},
                body: '会在服务端生成归档。若配置了远端，会上传该归档。这里不填写备份密钥。已经上传的备份不能在这个页面里撤销。',
              })
            }
          >
            备份
          </Button>
          {results.memory_backup_qdrant ? (
            <Banner tone={results.memory_backup_qdrant.tone} text={results.memory_backup_qdrant.text} />
          ) : null}
          <Button
            className="maint-action"
            disabled={busy}
            onClick={() =>
              ask({
                tool: 'memory_backup_qdrant',
                title: '备份向量快照',
                payload: {},
                body: '会创建 Qdrant 集合快照，压缩并加密后上传到默认对象存储。快照较大，页面可能等待数分钟；已上传的备份不能在这个页面里撤销。',
              })
            }
          >
            备份向量快照
          </Button>
          {results.memory_backup_state ? (
            <Banner tone={results.memory_backup_state.tone} text={results.memory_backup_state.text} />
          ) : null}
          <Button
            className="maint-action"
            disabled={busy}
            onClick={() =>
              ask({
                tool: 'memory_backup_state',
                title: '备份状态与配置',
                payload: {},
                body: '会备份 SQLite 状态库、配置库与密钥、环境文件、证书和少量关键配置，并加密上传到默认对象存储。已上传的备份不能在这个页面里撤销。',
              })
            }
          >
            备份状态与配置
          </Button>
          {results.memory_backup_graphiti ? (
            <Banner tone={results.memory_backup_graphiti.tone} text={results.memory_backup_graphiti.text} />
          ) : null}
          <Button
            className="maint-action"
            disabled={busy}
            onClick={() =>
              ask({
                tool: 'memory_backup_graphiti',
                title: '备份 Graphiti 图库',
                payload: {},
                body: '会从 Graphiti 主机读取最新 neo4j.dump 与 MANIFEST，打包并加密后上传到默认对象存储。不会删除或恢复远端图库。',
              })
            }
          >
            备份 Graphiti 图库
          </Button>
        </article>
        <article className="card maint-card maint-card--restore">
          <div className="maint-card-head">
            <MaintIcon kind="restore" />
            <div>
              <h2>从归档恢复</h2>
            </div>
          </div>
          <label className="maint-field">
            <span className="sr-only">归档文件名</span>
            <input
              type="text"
              value={restoreName}
              aria-label="归档文件名"
              placeholder="归档文件名，留空用最新"
              spellCheck={false}
              onChange={(event) => setRestoreName(event.target.value)}
            />
          </label>
          {results.memory_restore ? (
            <Banner tone={results.memory_restore.tone} text={results.memory_restore.text} />
          ) : null}
          <Button
            variant="danger"
            className="maint-action"
            disabled={busy}
            onClick={() => {
              const name = fileOrNull(restoreName)
              if (restoreName.trim() && !name) return
              ask({
                tool: 'memory_restore',
                title: '从归档恢复',
                danger: true,
                payload: name ? { name } : {},
                body: `将按归档正文重算向量，并回放 graph.json。\n文件名：${name || '最新归档'}。\n这会改写记忆库里对应的记录。`,
              })
            }}
          >
            恢复
          </Button>
          <label className="maint-field">
            <span className="sr-only">备份类型</span>
            <Select
              value={restoreKind}
              ariaLabel="备份类型"
              onChange={setRestoreKind}
              options={[
                { value: 'memory', label: '记忆正文' },
                { value: 'qdrant', label: 'Qdrant 向量快照' },
                { value: 'state', label: '状态与配置' },
                { value: 'graphiti', label: 'Graphiti 图库' },
              ]}
            />
          </label>
          {results.memory_backup_restore ? (
            <Banner tone={results.memory_backup_restore.tone} text={results.memory_backup_restore.text} />
          ) : null}
          <Button
            className="maint-action"
            disabled={busy}
            onClick={() => {
              const name = fileOrNull(restoreName)
              if (restoreName.trim() && !name) return
              ask({
                tool: 'memory_backup_restore',
                title: '查看单一恢复计划',
                payload: { kind: restoreKind, name: name || '', confirm: false },
                body: `只读取所选备份的影响清单，不写入现场。\n类型：${restoreKind}。\n文件：${name || '最新'}。`,
              })
            }}
          >
            查看恢复计划
          </Button>
          <Button
            variant="danger"
            className="maint-action"
            disabled={busy}
            onClick={() => {
              const name = fileOrNull(restoreName)
              if (restoreName.trim() && !name) return
              ask({
                tool: 'memory_backup_restore',
                title: '执行单一恢复',
                danger: true,
                payload: { kind: restoreKind, name: name || '', confirm: true },
                body: `将恢复所选类型并保留现场回滚点。\n类型：${restoreKind}。\n文件：${name || '最新'}。\nQdrant、状态与统一恢复要求先停止 ai-memory 服务。`,
              })
            }}
          >
            执行单一恢复
          </Button>
          {results.memory_backup_restore_all ? (
            <Banner
              tone={results.memory_backup_restore_all.tone}
              text={results.memory_backup_restore_all.text}
            />
          ) : null}
          <Button
            variant="danger"
            className="maint-action"
            disabled={busy}
            onClick={() =>
              ask({
                tool: 'memory_backup_restore_all',
                title: '执行统一恢复',
                danger: true,
                payload: { confirm: true },
                body: '将按状态与配置 → Qdrant（或正文回退）→ Graphiti 的顺序恢复。任一层失败立即停止，并保留已完成层的回滚点。必须先停止 ai-memory 服务。',
              })
            }
          >
            执行统一恢复
          </Button>
        </article>
        <article className="card maint-card maint-card--export">
          <div className="maint-card-head">
            <MaintIcon kind="export" />
            <div>
              <h2>导出</h2>
            </div>
          </div>
          <label className="maint-field">
            <span className="sr-only">导出文件名</span>
            <input
              type="text"
              value={exportName}
              aria-label="导出文件名"
              placeholder="memories.json.gz，留空自动命名"
              spellCheck={false}
              onChange={(event) => setExportName(event.target.value)}
            />
          </label>
          {results.memory_export ? (
            <Banner tone={results.memory_export.tone} text={results.memory_export.text} />
          ) : null}
          <Button
            variant="primary"
            className="maint-action"
            disabled={busy}
            onClick={() => {
              const name = fileOrNull(exportName)
              if (exportName.trim() && !name) return
              ask({
                tool: 'memory_export',
                title: '导出',
                payload: name ? { path: name } : {},
                body: `导出到 data/exports/${name || '（由服务命名）'}。\n压缩后和展开后都不超过 32 MiB。不写到其他路径。`,
              })
            }}
          >
            导出
          </Button>
        </article>
        <article className="card maint-card maint-card--import">
          <div className="maint-card-head">
            <MaintIcon kind="import" />
            <div>
              <h2>导入</h2>
            </div>
          </div>
          <label className="maint-field">
            <span className="sr-only">导入文件名</span>
            <input
              type="text"
              value={importName}
              aria-label="导入文件名"
              placeholder="例如 memories.json.gz"
              spellCheck={false}
              onChange={(event) => setImportName(event.target.value)}
            />
          </label>
          {results.memory_import ? (
            <Banner tone={results.memory_import.tone} text={results.memory_import.text} />
          ) : null}
          <Button
            variant="danger"
            className="maint-action"
            disabled={busy}
            onClick={() => {
              if (!importName.trim()) {
                setFormError('导入要填写 data/exports/ 下的文件名。')
                return
              }
              const name = fileOrNull(importName)
              if (!name) return
              ask({
                tool: 'memory_import',
                title: '导入',
                danger: true,
                payload: { path: name },
                body: `从 data/exports/${name} 导入当前集合，并重新计算向量。\n压缩后和展开后都不超过 32 MiB。`,
              })
            }}
          >
            导入
          </Button>
        </article>
      </section>
      <section className="config-block">
        <header className="overview-head">
          <h2>备份历史</h2>
        </header>
        <div className="history-filters" role="group" aria-label="备份历史筛选">
          <label className="history-filter history-filter-keyword">
            <span>ID / 文件名</span>
            <SearchInput
              value={historyDraft.keyword}
              onChange={(value) => updateHistoryDraft({ keyword: value })}
              onEnter={commitHistoryFilters}
              onClear={() => updateHistoryDraft({ keyword: '' })}
              placeholder="输入 ID 或归档文件名"
              ariaLabel="按 ID 或文件名筛选备份历史"
              maxLength={100}
            />
          </label>
          <label className="history-filter">
            <span>结果</span>
            <Select
              value={historyDraft.result}
              ariaLabel="结果"
              onChange={(next) =>
                updateHistoryDraft({ result: next as HistoryFilters['result'] })
              }
              options={[
                { value: '', label: '全部结果' },
                { value: 'true', label: '成功' },
                { value: 'false', label: '失败' },
              ]}
            />
          </label>
          <label className="history-filter">
            <span>触发</span>
            <Select
              value={historyDraft.reason}
              ariaLabel="触发"
              onChange={(next) => updateHistoryDraft({ reason: next })}
              options={[{ value: '', label: '全部触发' }, ...items('backup_reason')]}
            />
          </label>
          <label className="history-filter">
            <span>目标</span>
            <Select
              value={historyDraft.target}
              ariaLabel="目标"
              onChange={(next) => updateHistoryDraft({ target: next })}
              options={[{ value: '', label: '全部目标' }, ...items('backup_target')]}
            />
          </label>
          <label className="history-filter">
            <span>开始日期</span>
            <input
              type="date"
              value={historyDraft.from}
              max={historyDraft.to || undefined}
              onChange={(event) => updateHistoryDraft({ from: event.target.value })}
            />
          </label>
          <label className="history-filter">
            <span>结束日期</span>
            <input
              type="date"
              value={historyDraft.to}
              min={historyDraft.from || undefined}
              onChange={(event) => updateHistoryDraft({ to: event.target.value })}
            />
          </label>
          <div className="history-filter-actions">
            <Button
              variant="primary"
              className="refresh"
              disabled={historyLoading}
              onClick={() => setHistoryReload((value) => value + 1)}
            >
              {historyLoading ? '读取中' : '刷新'}
            </Button>
            <Button onClick={resetHistoryFilters}>重置</Button>
          </div>
        </div>
        {historyError ? <Banner tone="bad" text={historyError} /> : null}
        <div className="table-wrap-new">
          <table className="models-table maintenance-table">
            <thead>
              <tr>
                <th>ID</th>
                <th>开始时间</th>
                <th>结果</th>
                <th>触发</th>
                <th>目标</th>
                <th>归档文件</th>
                <th>大小</th>
                <th>记忆数</th>
                <th style={{ textAlign: 'right' }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {!history || history.records.length === 0 ? (
                <tr>
                  <td colSpan={9} className="empty">
                    {historyLoading
                      ? '正在读取…'
                      : historyError
                        ? '读取失败。'
                        : historyFiltered
                          ? '没有匹配的备份记录。'
                          : '还没有备份记录。'}
                  </td>
                </tr>
              ) : (
                history.records.map((record) => (
                  <tr key={record.id}>
                    <td className="mono">{record.id}</td>
                    <td>{formatStamp(record.started_at)}</td>
                    <td>
                      <Tag tone={record.ok ? 'success' : 'danger'}>
                        {record.ok ? '成功' : '失败'}
                      </Tag>
                    </td>
                    <td>
                      <Tag>{label('backup_reason', record.reason)}</Tag>
                    </td>
                    <td>
                      <Tag>{label('backup_target', record.target)}</Tag>
                    </td>
                    <td className="url-cell mono" title={record.name}>
                      {record.name || '—'}
                    </td>
                    <td>{sizeText(record.bytes)}</td>
                    <td>{record.count}</td>
                    <td style={{ textAlign: 'right' }}>
                      <div className="row-actions">
                        <Button size="sm" onClick={() => setDetailId(record.id)}>
                          查看
                        </Button>
                      </div>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
        <Pager
          page={history?.pagination.page ?? historyPage}
          pages={history?.pagination.total_pages ?? 1}
          total={history?.pagination.total ?? 0}
          pageSize={history?.pagination.page_size ?? historyPageSize}
          hasPrev={Boolean(history?.pagination.has_prev)}
          hasNext={Boolean(history?.pagination.has_next)}
          loading={historyLoading}
          onPrev={() => setHistoryPage(Math.max(1, (history?.pagination.page ?? historyPage) - 1))}
          onNext={() => setHistoryPage((history?.pagination.page ?? historyPage) + 1)}
          onPage={setHistoryPage}
          onPageSize={(size) => {
            setHistoryPageSize(size)
            setHistoryPage(1)
          }}
        />
      </section>
      {pending ? (
        <ConfirmDialog
          title={pending.title}
          body={pending.body}
          confirmLabel="确认执行"
          danger={pending.danger}
          busy={busy}
          onCancel={() => setPending(null)}
          onConfirm={() => void run()}
        />
      ) : null}
      {detailId !== null ? (
        <BackupDetailDialog
          id={detailId}
          record={detail}
          error={detailError}
          loading={detailLoading}
          onClose={() => setDetailId(null)}
        />
      ) : null}
    </div>
  )
}

function BackupDetailDialog({
  id,
  record,
  error,
  loading,
  onClose,
}: {
  id: number
  record: BackupDetail | null
  error: string | null
  loading: boolean
  onClose: () => void
}) {
  const { label } = useDictionaries()

  return (
    <Modal
      title={`备份记录 #${id}`}
      wide
      onClose={onClose}
      footer={<Button onClick={onClose}>关闭</Button>}
    >
      {error ? <Banner tone="bad" text={error} /> : null}
      {loading ? <p className="empty">正在读取…</p> : null}
      {record ? (
        <>
          <div className="dialog-meta">
            <Tag tone={record.ok ? 'success' : 'danger'}>
              {record.ok ? '成功' : '失败'}
            </Tag>
            <span>
              开始 <b>{formatStamp(record.started_at)}</b>
            </span>
            <span>
              结束 <b>{formatStamp(record.finished_at)}</b>
            </span>
            <span>
              耗时 <b>{durationText(record.started_at, record.finished_at)}</b>
            </span>
          </div>
          <div className="dialog-body">
            <dl className="backup-detail">
              <div>
                <dt>触发方式</dt>
                <dd>{label('backup_reason', record.reason)}</dd>
              </div>
              <div>
                <dt>目标</dt>
                <dd>{label('backup_target', record.target)}</dd>
              </div>
              <div>
                <dt>归档文件</dt>
                <dd className="mono">{record.name || '—'}</dd>
              </div>
              <div>
                <dt>大小</dt>
                <dd>{sizeText(record.bytes)}</dd>
              </div>
              <div>
                <dt>记忆条数</dt>
                <dd>{record.count}</dd>
              </div>
              <div>
                <dt>本地路径</dt>
                <dd className="mono">{record.local || '—'}</dd>
              </div>
              <div>
                <dt>远端地址</dt>
                <dd className="mono">{record.remote || '—'}</dd>
              </div>
              <div>
                <dt>错误</dt>
                <dd className={record.error ? 'bad' : undefined}>{record.error || '—'}</dd>
              </div>
            </dl>
          </div>
        </>
      ) : null}
    </Modal>
  )
}