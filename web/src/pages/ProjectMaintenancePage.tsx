import { useState } from 'react'
import { ApiError, errorText, postTool } from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { ConfirmDialog } from '../components/ConfirmDialog.tsx'
import { ProjectField } from '../components/ProjectField.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Card } from '../components/ui/Card.tsx'
import { useSession } from '../session.tsx'

const DELETE_ERRORS: Record<string, string> = {
  'cannot delete global': '不能删除全局记忆。请填写一个具体项目。',
  'delete requires Qdrant': '删除需要向量库，当前没有连上。',
  'memory store is busy, retry shortly': '记忆库正忙，请稍后再试。',
  'delete failed': '删除中途失败。',
  'unrecognized git remote': '这个地址认不出是 git 远程。',
  'project path is empty': '项目路径是空的。',
  'project must be a git remote, a slug, or a repository path':
    '项目需要是 git 地址、短名称，或仓库路径。',
  'internal error; see service logs': '服务内部错误，详情在服务日志里。',
}

function noop() {}

function countOf(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0
}

function migrateText(result: Record<string, unknown>, source: string, target: string): string {
  const moved = countOf(result.moved)
  const folded = countOf(result.folded)
  const failed = countOf(result.failed)
  const from = typeof result.source === 'string' && result.source ? result.source : source
  const to = typeof result.target === 'string' && result.target ? result.target : target
  if (result.ok === false && moved === 0 && folded === 0 && failed === 0) {
    return `迁移没有完成：${String(result.error || '服务端没有返回原因')}`
  }
  if (result.note === 'source and target are the same scope') {
    return `「${from}」和「${to}」解析到了同一个记忆范围，没有需要迁移的记录。`
  }
  const prefix = result.ok === false ? '迁移未完全成功' : '迁移完成'
  const counts = [`移动 ${moved} 条`, `折叠 ${folded} 条`]
  if (failed > 0) counts.push(`失败 ${failed} 条`)
  return `${prefix}：${counts.join('，')}。${from} → ${to}`
}

function deleteExplain(payload: Record<string, unknown> | null, fallback: string): string {
  const error = typeof payload?.error === 'string' ? payload.error : ''
  const known = DELETE_ERRORS[error] ?? fallback
  const count = typeof payload?.count === 'number' && Number.isFinite(payload.count) ? payload.count : null
  if (count !== null && count > 0 && payload?.ok !== true) return `${known}已删除 ${count} 条。`
  return known
}

function deleteText(payload: Record<string, unknown>, typed: string): string {
  const count = countOf(payload.count)
  const project = typeof payload.project === 'string' && payload.project ? payload.project : typed
  if (count === 0) return `「${project}」下没有记忆。`
  return `已删除「${project}」的 ${count} 条记忆。`
}

/** 项目范围的两种不可逆操作放在一页：迁移是改归属，删除是清空，规则各列一张卡。 */
export function ProjectMaintenancePage() {
  const { token } = useSession()
  const [source, setSource] = useState('')
  const [target, setTarget] = useState('')
  const [migratePending, setMigratePending] = useState(false)
  const [migrateBusy, setMigrateBusy] = useState(false)
  const [migrateError, setMigrateError] = useState<string | null>(null)
  const [migrateResult, setMigrateResult] = useState<Record<string, unknown> | null>(null)

  const [project, setProject] = useState('')
  const [deletePending, setDeletePending] = useState(false)
  const [deleteBusy, setDeleteBusy] = useState(false)
  const [deleteError, setDeleteError] = useState<string | null>(null)
  const [deleteNotice, setDeleteNotice] = useState<string | null>(null)

  const sourceName = source.trim()
  const targetName = target.trim()
  const migrateReady = Boolean(sourceName && targetName && sourceName !== targetName)
  const deleteName = project.trim()

  function askMigrate() {
    setMigrateError(null)
    if (!sourceName || !targetName) {
      setMigrateError('源项目和目标项目都要填写。')
      return
    }
    if (sourceName === targetName) {
      setMigrateError('源项目和目标项目相同，不需要迁移。')
      return
    }
    setMigrateResult(null)
    setMigratePending(true)
  }

  async function runMigrate() {
    setMigrateBusy(true)
    try {
      const payload = await postTool(
        'memory_migrate_project',
        { source: sourceName, target: targetName },
        token,
      )
      setMigrateResult(payload)
      setMigrateError(null)
    } catch (reason) {
      setMigrateError(errorText(reason))
    } finally {
      setMigrateBusy(false)
      setMigratePending(false)
    }
  }

  function askDelete() {
    setDeleteError(null)
    setDeleteNotice(null)
    if (!deleteName) {
      setDeleteError('请填写要删除的项目。全局记忆不能从这里删除。')
      return
    }
    setDeletePending(true)
  }

  async function runDelete() {
    setDeleteBusy(true)
    try {
      const payload = await postTool('memory_delete_scope', { project: deleteName }, token)
      setDeleteNotice(deleteText(payload, deleteName))
      setDeleteError(null)
    } catch (reason) {
      const payload = reason instanceof ApiError ? reason.payload : null
      setDeleteNotice(null)
      setDeleteError(deleteExplain(payload, errorText(reason)))
    } finally {
      setDeleteBusy(false)
      setDeletePending(false)
    }
  }

  return (
    <div className="page">
      <section className="maint maint-compact maint-two">
        <Card title="迁移项目记忆">
          {migrateError ? (
            <Banner tone="bad" text={migrateError} onClose={() => setMigrateError(null)} />
          ) : null}
          {migrateResult ? (
            migrateResult.ok === false ? (
              <Banner
                tone="bad"
                text={migrateText(migrateResult, sourceName, targetName)}
                onClose={() => setMigrateResult(null)}
              />
            ) : (
              <FlashBanner
                text={migrateText(migrateResult, sourceName, targetName)}
                onClose={() => setMigrateResult(null)}
              />
            )
          ) : null}
          <div className="stack migrate-form">
            <label>
              源项目
              <ProjectField
                value={source}
                placeholder="选择或输入要迁出的项目"
                onChange={setSource}
                onSelect={setSource}
                onFlush={noop}
              />
            </label>
            <label>
              目标项目
              <ProjectField
                value={target}
                placeholder="选择或输入要迁入的项目"
                onChange={setTarget}
                onSelect={setTarget}
                onFlush={noop}
              />
            </label>
          </div>
          <p className="muted-hint">
            聚焦输入框会列出已有项目及记忆条数，也可以直接输入新的项目标识。源项目和目标项目不能相同。
          </p>
          <Button variant="primary" disabled={migrateBusy || !migrateReady} onClick={askMigrate}>
            {migrateBusy ? '迁移中' : '开始迁移'}
          </Button>
        </Card>
        <Card title="删除一个项目的记忆">
          {deleteError ? (
            <Banner tone="bad" text={deleteError} onClose={() => setDeleteError(null)} />
          ) : null}
          {deleteNotice ? (
            <FlashBanner text={deleteNotice} onClose={() => setDeleteNotice(null)} />
          ) : null}
          <div className="stack migrate-form">
            <label>
              项目
              <ProjectField
                value={project}
                placeholder="选择或输入要删除的项目"
                onChange={setProject}
                onSelect={setProject}
                onFlush={noop}
              />
            </label>
          </div>
          <p className="muted-hint">
            会删掉这个项目下的全部记忆，包括核心记忆。留空会被当成全局，服务会拒绝。
          </p>
          <Button variant="primary" disabled={deleteBusy || !deleteName} onClick={askDelete}>
            {deleteBusy ? '删除中' : '删除该项目'}
          </Button>
        </Card>
        <Card title="迁移规则">
          <ul className="config-list">
            <li>源项目下的全部记忆会改挂到目标项目，向量不会重新计算。</li>
            <li>目标项目里已有相同正文的记忆会保留，源项目中的重复项会被删除（折叠）。</li>
            <li>迁移会改写整个项目范围，不能自动回滚，建议先到「备份与恢复」做一次备份。</li>
            <li>结果会显示移动、折叠和失败的条数。</li>
          </ul>
        </Card>
        <Card title="删除规则">
          <ul className="config-list">
            <li>只作用于填写的这一个项目，向量库里对应的点会去掉。</li>
            <li>中途失败时，已经删掉的条数仍会显示，其余记录保留。</li>
            <li>建议先到「备份与恢复」做一次备份。这里不能自动恢复。</li>
          </ul>
        </Card>
      </section>
      {migratePending ? (
        <ConfirmDialog
          title="确认迁移项目记忆"
          body={`源项目：${sourceName}\n目标项目：${targetName}\n\n迁移会改写这两个范围里的记忆归属，重复内容会被折叠删除，向量不会重新计算，也不能自动回滚。`}
          confirmLabel="开始迁移"
          danger
          busy={migrateBusy}
          onCancel={() => setMigratePending(false)}
          onConfirm={() => void runMigrate()}
        />
      ) : null}
      {deletePending ? (
        <ConfirmDialog
          title="确认删除项目记忆"
          body={`项目：${deleteName}\n\n该项目下的全部记忆都会删除，包括核心记忆。不能自动恢复。`}
          confirmLabel="删除"
          danger
          busy={deleteBusy}
          onCancel={() => {
            if (!deleteBusy) setDeletePending(false)
          }}
          onConfirm={() => void runDelete()}
        />
      ) : null}
    </div>
  )
}
