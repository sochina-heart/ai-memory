import { useEffect, useState } from 'react'
import {
  createScopedToken,
  errorText,
  isAbort,
  loadScopedTokens,
  revokeScopedToken,
  rotateScopedToken,
  type ScopedToken,
  type ScopedTokenIssued,
} from '../api.ts'
import { formatDateTime } from '../format.ts'
import { useSession } from '../session.tsx'
import { Banner, FlashBanner } from './Banner.tsx'
import { ConfirmDialog } from './ConfirmDialog.tsx'
import { CopyButton } from './CopyButton.tsx'
import { ProjectField } from './ProjectField.tsx'
import { Button } from './ui/Button.tsx'
import { Modal } from './ui/Modal.tsx'
import { Select } from './ui/Select.tsx'
import { Tag } from './ui/Tag.tsx'

const ROLE_LABEL: Record<string, string> = {
  read: '只读',
  write: '可写',
}

const SCOPE_LABEL: Record<string, string> = {
  all: '全部',
  project: '某个项目',
  global: '仅全局',
}

const ERROR_TEXT: Record<string, string> = {
  'role must be read or write': '权限只能是只读或可写。',
  'scope must be all, project, or global': '范围只能是全部、某个项目或仅全局。',
  'project is required': '某个项目的令牌要填写项目。',
  'project is only set when scope is project': '只有范围为某个项目时才填写项目。',
  'expires_at must be ISO-8601': '到期时间格式不对。',
  'expires_at is already past': '到期时间已经过去。',
  'label is too long': '备注不能超过 80 个字。',
  'grace_hours must be 1-168': '宽限小时要是 1 到 168 的整数。',
  'token not found': '没有找到这把令牌。',
  'token is already revoked': '这把令牌已经撤销。',
  forbidden: '只有管理员令牌能管理分权限令牌。',
  'token store unavailable': '令牌库暂时不可用。',
}

type Draft = {
  role: string
  scope: string
  project: string
  expires: string
  label: string
}

const EMPTY_DRAFT: Draft = {
  role: 'read',
  scope: 'all',
  project: '',
  expires: '',
  label: '',
}

function tokenError(reason: unknown): string {
  const text = errorText(reason)
  return ERROR_TEXT[text] ?? text
}

function expiryIso(local: string): string {
  const parsed = new Date(local)
  if (Number.isNaN(parsed.getTime())) return local
  return parsed.toISOString()
}

function stillOpen(value: string): boolean {
  if (!value) return false
  const parsed = Date.parse(value)
  return Number.isFinite(parsed) && parsed > Date.now()
}

function tokenStatus(row: ScopedToken): {
  text: string
  tone: 'success' | 'warning' | 'danger' | 'info'
} {
  if (row.revoked_at) {
    if (stillOpen(row.grace_until)) return { text: '宽限中', tone: 'warning' }
    return { text: '已撤销', tone: 'danger' }
  }
  if (row.expires_at && !stillOpen(row.expires_at)) return { text: '已过期', tone: 'info' }
  return { text: '可用', tone: 'success' }
}

function canRotate(row: ScopedToken): boolean {
  return !row.revoked_at
}

function canRevoke(row: ScopedToken): boolean {
  return !row.revoked_at || stillOpen(row.grace_until)
}

function scopeText(row: ScopedToken): string {
  if (row.scope === 'project') return row.project ? `项目 ${row.project}` : '某个项目'
  return SCOPE_LABEL[row.scope] ?? row.scope
}

export function ScopedTokensPanel({ onClose }: { onClose: () => void }) {
  const { token } = useSession()
  const [rows, setRows] = useState<ScopedToken[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [creating, setCreating] = useState(false)
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT)
  const [issued, setIssued] = useState<ScopedTokenIssued | null>(null)
  const [rotating, setRotating] = useState<ScopedToken | null>(null)
  const [graceHours, setGraceHours] = useState('24')
  const [revoking, setRevoking] = useState<ScopedToken | null>(null)
  const nested = creating || Boolean(rotating) || Boolean(issued) || Boolean(revoking)

  function reload(signal: AbortSignal) {
    return loadScopedTokens(token, signal)
      .then((next) => {
        setRows(next.tokens ?? [])
        setError(null)
      })
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setError(tokenError(reason))
      })
  }

  useEffect(() => {
    const controller = new AbortController()
    loadScopedTokens(token, controller.signal)
      .then((next) => {
        setRows(next.tokens ?? [])
        setError(null)
      })
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setError(tokenError(reason))
      })
    return () => controller.abort()
  }, [token])

  async function onCreate() {
    const label = draft.label.trim()
    if (label.length > 80) {
      setError('备注不能超过 80 个字。')
      return
    }
    if (draft.scope === 'project' && !draft.project.trim()) {
      setError('某个项目的令牌要填写项目。')
      return
    }
    let expires = ''
    if (draft.expires.trim()) {
      const parsed = new Date(draft.expires)
      if (Number.isNaN(parsed.getTime())) {
        setError('到期时间格式不对。')
        return
      }
      if (parsed.getTime() <= Date.now()) {
        setError('到期时间已经过去。')
        return
      }
      expires = expiryIso(draft.expires)
    }
    setBusy(true)
    try {
      const next = await createScopedToken(
        {
          role: draft.role,
          scope: draft.scope,
          project: draft.scope === 'project' ? draft.project.trim() : '',
          expires_at: expires,
          label,
        },
        token,
      )
      setCreating(false)
      setDraft(EMPTY_DRAFT)
      setIssued(next)
      setNotice('已签发。明文只显示这一次。')
      setError(null)
      await reload(new AbortController().signal)
    } catch (reason) {
      if (!isAbort(reason)) setError(tokenError(reason))
    } finally {
      setBusy(false)
    }
  }

  async function onRotate() {
    if (!rotating) return
    const hours = Number(graceHours)
    if (!graceHours.trim() || !Number.isInteger(hours) || hours < 1 || hours > 168) {
      setError('宽限小时要是 1 到 168 的整数。')
      return
    }
    setBusy(true)
    try {
      const next = await rotateScopedToken(rotating.id, hours, token)
      setRotating(null)
      setIssued(next)
      setNotice('已轮换。新令牌明文只显示这一次。')
      setError(null)
      await reload(new AbortController().signal)
    } catch (reason) {
      if (!isAbort(reason)) setError(tokenError(reason))
    } finally {
      setBusy(false)
    }
  }

  async function onRevoke() {
    if (!revoking) return
    setBusy(true)
    try {
      await revokeScopedToken(revoking.id, token)
      setRevoking(null)
      setNotice('已撤销。')
      setError(null)
      await reload(new AbortController().signal)
    } catch (reason) {
      if (!isAbort(reason)) setError(tokenError(reason))
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <Modal
        title="分权限令牌"
        wide
        closeDisabled={nested || busy}
        onClose={onClose}
        footer={<Button onClick={onClose}>关闭</Button>}
      >
        <div className="dialog-body">
          <p className="form-note">签发只读或可写的分权限令牌。明文只显示一次，列表不返回明文。</p>
          {error ? <Banner tone="bad" text={error} /> : null}
          {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
          <div className="toolbar">
            <Button
              variant="primary"
              disabled={busy}
              onClick={() => {
                setDraft(EMPTY_DRAFT)
                setCreating(true)
              }}
            >
              签发
            </Button>
            <Button disabled={busy} onClick={() => void reload(new AbortController().signal)}>
              刷新
            </Button>
          </div>
          {!rows && !error ? <p className="empty">正在读取…</p> : null}
          {rows ? (
            <div className="table-wrap-new">
              <table className="models-table scoped-token-table">
                <thead>
                  <tr>
                    <th>备注</th>
                    <th>权限</th>
                    <th>范围</th>
                    <th>到期</th>
                    <th>状态</th>
                    <th>创建</th>
                    <th style={{ textAlign: 'right' }}>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.length === 0 ? (
                    <tr>
                      <td colSpan={7} className="empty">
                        还没有分权限令牌。
                      </td>
                    </tr>
                  ) : (
                    rows.map((row) => {
                      const status = tokenStatus(row)
                      return (
                        <tr key={row.id}>
                          <td>
                            {row.label || '—'}
                            <div className="mono">{row.id}</div>
                          </td>
                          <td>{ROLE_LABEL[row.role] ?? row.role}</td>
                          <td>{scopeText(row)}</td>
                          <td>{row.expires_at ? formatDateTime(row.expires_at) : '不过期'}</td>
                          <td>
                            <Tag tone={status.tone}>{status.text}</Tag>
                          </td>
                          <td>{formatDateTime(row.created_at)}</td>
                          <td style={{ textAlign: 'right' }}>
                            <div className="row-actions">
                              {canRevoke(row) ? (
                                <Button
                                  size="sm"
                                  variant="danger"
                                  disabled={busy}
                                  onClick={() => setRevoking(row)}
                                >
                                  撤销
                                </Button>
                              ) : null}
                              {canRotate(row) ? (
                                <Button
                                  size="sm"
                                  disabled={busy}
                                  onClick={() => {
                                    setGraceHours('24')
                                    setRotating(row)
                                  }}
                                >
                                  轮换
                                </Button>
                              ) : null}
                            </div>
                          </td>
                        </tr>
                      )
                    })
                  )}
                </tbody>
              </table>
            </div>
          ) : null}
        </div>
      </Modal>

      {creating ? (
        <Modal
          title="签发分权限令牌"
          wide
          onClose={() => {
            if (!busy) setCreating(false)
          }}
          closeDisabled={busy}
          footer={
            <>
              <Button disabled={busy} onClick={() => setCreating(false)}>
                取消
              </Button>
              <Button variant="primary" type="submit" form="scoped-token-form" disabled={busy}>
                {busy ? '提交中' : '签发'}
              </Button>
            </>
          }
        >
          <form
            id="scoped-token-form"
            className="model-form-body model-form-body--two-col"
            onSubmit={(event) => {
              event.preventDefault()
              void onCreate()
            }}
          >
            <label>
              权限
              <Select
                value={draft.role}
                ariaLabel="权限"
                disabled={busy}
                onChange={(next) => setDraft((current) => ({ ...current, role: next }))}
                options={[
                  { value: 'read', label: '只读' },
                  { value: 'write', label: '可写' },
                ]}
              />
            </label>
            <label>
              范围
              <Select
                value={draft.scope}
                ariaLabel="范围"
                disabled={busy}
                onChange={(next) =>
                  setDraft((current) => ({
                    ...current,
                    scope: next,
                    project: next === 'project' ? current.project : '',
                  }))
                }
                options={[
                  { value: 'all', label: '全部' },
                  { value: 'project', label: '某个项目' },
                  { value: 'global', label: '仅全局' },
                ]}
              />
            </label>
            {draft.scope === 'project' ? (
              <label className="span-2">
                项目
                <ProjectField
                  value={draft.project}
                  placeholder="选择或输入项目"
                  onChange={(value) => setDraft((current) => ({ ...current, project: value }))}
                  onSelect={(value) => setDraft((current) => ({ ...current, project: value }))}
                  onFlush={() => undefined}
                />
              </label>
            ) : null}
            <label>
              到期（可留空）
              <input
                type="datetime-local"
                value={draft.expires}
                disabled={busy}
                onChange={(event) => setDraft((current) => ({ ...current, expires: event.target.value }))}
              />
            </label>
            <label>
              备注（可留空）
              <input
                value={draft.label}
                disabled={busy}
                maxLength={80}
                onChange={(event) => setDraft((current) => ({ ...current, label: event.target.value }))}
              />
            </label>
          </form>
        </Modal>
      ) : null}

      {rotating ? (
        <Modal
          title="轮换分权限令牌"
          onClose={() => {
            if (!busy) setRotating(null)
          }}
          closeDisabled={busy}
          footer={
            <>
              <Button disabled={busy} onClick={() => setRotating(null)}>
                取消
              </Button>
              <Button variant="primary" type="submit" form="scoped-token-rotate" disabled={busy}>
                {busy ? '提交中' : '轮换'}
              </Button>
            </>
          }
        >
          <form
            id="scoped-token-rotate"
            className="model-form-body"
            onSubmit={(event) => {
              event.preventDefault()
              void onRotate()
            }}
          >
            <p className="form-note">会签发一把新令牌。旧令牌在宽限结束前仍可用，之后作废。</p>
            <label>
              宽限小时
              <input
                inputMode="numeric"
                value={graceHours}
                disabled={busy}
                onChange={(event) => setGraceHours(event.target.value)}
              />
            </label>
          </form>
        </Modal>
      ) : null}

      {issued ? (
        <Modal
          title="请立即复制令牌"
          onClose={() => setIssued(null)}
          footer={
            <>
              <CopyButton text={issued.token} label="复制令牌" />
              <Button variant="primary" onClick={() => setIssued(null)}>
                已保存
              </Button>
            </>
          }
        >
          <p className="form-note">关闭后无法再查看明文。列表里只保留编号和权限。</p>
          <p className="pre mono">{issued.token}</p>
        </Modal>
      ) : null}

      {revoking ? (
        <ConfirmDialog
          title="撤销分权限令牌"
          body={`撤销后这把令牌马上失效${revoking.label ? `（${revoking.label}）` : ''}。`}
          confirmLabel="撤销"
          danger
          busy={busy}
          onConfirm={() => void onRevoke()}
          onCancel={() => {
            if (!busy) setRevoking(null)
          }}
        />
      ) : null}
    </>
  )
}
