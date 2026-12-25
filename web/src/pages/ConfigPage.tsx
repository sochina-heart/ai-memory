import { Fragment, useEffect, useState } from 'react'
import {
  errorText,
  isAbort,
  loadConfig,
  loadScopedTokens,
  saveConfig,
  type ConfigField,
  type ConfigKind,
  type ConfigView,
  type ScopedToken,
} from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { ScopedTokensPanel } from '../components/ScopedTokensPanel.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Modal } from '../components/ui/Modal.tsx'
import { Select } from '../components/ui/Select.tsx'
import { useSession } from '../session.tsx'

const MISSING: Record<string, string> = {
  llm: '语言模型',
  embedding: '嵌入',
  qdrant: 'Qdrant',
}

const MOVED = new Set([
  'llm',
  'embedding',
  'rerank',
  'storage',
  's3',
  'ftp',
  'webdav',
  'qdrant',
  'neo4j',
  'graphiti',
  'cache',
  'queue',
  'parser',
  'redis',
  'garnet',
  'nats',
])

type Draft = Record<string, string>

// 地址/路径这类长字段独占整行
function isWideField(name: string, label: string): boolean {
  return /(url|uri|path|endpoint|路径|地址|白名单|黑名单|webhook|可用到)/i.test(`${name} ${label}`)
}

type Block = { title: string; fields: ConfigField[] }

// 按后端给的 group 切段, 段内保持字段定义顺序 —— 开关紧跟自己那组参数,
// 不再被集中推到末尾。没有 group 时只有一段且标题为空, 走原来的平铺路径。
function sections(fields: ConfigField[]): Block[] {
  const order: string[] = []
  const grouped = new Map<string, ConfigField[]>()
  for (const field of fields) {
    const key = field.group ?? ''
    const bucket = grouped.get(key)
    if (bucket) {
      bucket.push(field)
      continue
    }
    grouped.set(key, [field])
    order.push(key)
  }
  return order.map((title) => ({ title, fields: grouped.get(title) ?? [] }))
}

// 用已保存的那条配置回填表单, 没保存过就是空的
function draftFrom(kind: ConfigKind): Draft {
  const profile = kind.profiles.find((item) => item.selected) ?? kind.profiles[0]
  const draft: Draft = { name: kind.multiple ? '' : profile?.name ?? 'default' }
  for (const field of kind.public_fields) {
    const raw = profile?.public[field.name]
    if (field.input === 'bool') draft[field.name] = typeof raw === 'boolean' ? String(raw) : ''
    else draft[field.name] = raw === undefined || raw === null ? '' : String(raw)
  }
  for (const field of kind.secret_fields) draft[field.name] = ''
  return draft
}

function draftsFrom(view: ConfigView): Record<string, Draft> {
  return Object.fromEntries(view.kinds.map((kind) => [kind.kind, draftFrom(kind)]))
}

// 列表里的摘要: 取前几个非布尔字段, 纯开关类型就显示开启数量
function kindSummary(kind: ConfigKind): string {
  const profile = kind.profiles.find((item) => item.selected) ?? kind.profiles[0]
  if (!profile) return '未配置'
  const parts = kind.public_fields
    .filter((field) => field.input !== 'bool')
    .map((field) => profile.public[field.name])
    .filter((value) => value !== undefined && value !== null && value !== '')
    .slice(0, 3)
    .map(String)
  if (parts.length) return parts.join(' · ')
  const enabled = kind.public_fields.filter(
    (field) => field.input === 'bool' && profile.public[field.name] === true,
  ).length
  return enabled ? `${enabled} 项开启` : '默认配置'
}

function scopedTokenSummary(rows: ScopedToken[] | null): string {
  if (!rows) return '读取中'
  if (rows.length === 0) return '还没有'
  const now = Date.now()
  const active = rows.filter((row) => {
    if (row.revoked_at) return false
    if (!row.expires_at) return true
    const expires = Date.parse(row.expires_at)
    return !Number.isFinite(expires) || expires > now
  }).length
  return active ? `${active} 把可用` : `${rows.length} 把`
}

function SettingsModal({
  kind,
  draft,
  locked,
  onChange,
  onSave,
  onClose,
}: {
  kind: ConfigKind
  draft: Draft
  locked: boolean
  onChange: (field: string, value: string) => void
  onSave: () => Promise<boolean>
  onClose: () => void
}) {
  const fields = kind.public_fields
  const blocks = sections(fields)
  // 只有声明过分组的配置才走分段渲染, 其余保持原来「参数 → 密钥 → 开关」的顺序
  const grouped = fields.some((field) => field.group)
  const flatInputs = [
    ...fields.filter((field) => field.input !== 'bool' && !isWideField(field.name, field.label)),
    ...fields.filter((field) => field.input !== 'bool' && isWideField(field.name, field.label)),
  ]
  const flatSwitches = fields.filter((field) => field.input === 'bool')

  const renderInput = (field: ConfigField) => {
    if (field.readonly && !(draft[field.name] ?? '').trim()) return null
    const wide = isWideField(field.name, field.label)
    const choices = field.choices ?? []
    return (
      <label key={field.name} className={wide ? 'span-2' : undefined}>
        {field.label}
        {field.optional && choices.length === 0 ? '（可留空）' : ''}
        {choices.length > 0 ? (
          <Select
            value={draft[field.name] ?? ''}
            ariaLabel={field.label}
            disabled={locked}
            onChange={(next) => onChange(field.name, next)}
            options={[
              ...(field.optional ? [{ value: '', label: '默认' }] : []),
              ...choices.map((choice) => ({
                value: choice,
                label: field.choice_labels?.[choice] ?? choice,
                disabled: field.choice_disabled?.includes(choice),
              })),
            ]}
          />
        ) : (
          <input
            inputMode={
              field.input === 'float' ? 'decimal' : field.input === 'int' ? 'numeric' : undefined
            }
            value={draft[field.name] ?? ''}
            disabled={locked || field.readonly}
            readOnly={field.readonly}
            onChange={(event) => onChange(field.name, event.target.value)}
          />
        )}
      </label>
    )
  }

  const renderSwitch = (field: ConfigField) => (
    <div key={field.name} className="form-field-row">
      <span className="form-field-label">{field.label}</span>
      <label className="switch">
        <input
          type="checkbox"
          checked={draft[field.name] === 'true'}
          disabled={locked}
          onChange={(event) => onChange(field.name, event.target.checked ? 'true' : 'false')}
        />
        <span className="switch-track" aria-hidden="true">
          <span className="switch-thumb" />
        </span>
      </label>
    </div>
  )

  return (
    <Modal
      title={kind.label}
      wide
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>取消</Button>
          <Button variant="primary" type="submit" form="settings-form" disabled={locked}>
            保存并选用
          </Button>
        </>
      }
    >
      <form
        id="settings-form"
        className="model-form-body model-form-body--two-col"
        onSubmit={async (event) => {
          event.preventDefault()
          if (await onSave()) onClose()
        }}
      >
          {kind.multiple ? (
            <label>
              名字
              <input
                value={draft.name}
                disabled={locked}
                onChange={(event) => onChange('name', event.target.value)}
              />
            </label>
          ) : null}

          {grouped
            ? blocks.map((block) => (
                <Fragment key={block.title}>
                  <div className="form-group-title span-2">{block.title}</div>
                  {block.fields.map((field) =>
                    field.input === 'bool' ? renderSwitch(field) : renderInput(field),
                  )}
                </Fragment>
              ))
            : flatInputs.map(renderInput)}

          {kind.secret_fields.map((field) => (
            <label key={field.name} className="span-2">
              {field.label}
              <input
                type="password"
                autoComplete="new-password"
                value={draft[field.name] ?? ''}
                disabled={locked}
                placeholder={kind.profiles.length > 0 ? '留空表示不修改' : undefined}
                onChange={(event) => onChange(field.name, event.target.value)}
              />
            </label>
          ))}

          {grouped ? null : flatSwitches.map(renderSwitch)}
        </form>
    </Modal>
  )
}

export function ConfigPage() {
  const { token } = useSession()
  const [view, setView] = useState<ConfigView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [drafts, setDrafts] = useState<Record<string, Draft>>({})
  const [openKind, setOpenKind] = useState<ConfigKind | null>(null)
  const [openTokens, setOpenTokens] = useState(false)
  const [scopedTokens, setScopedTokens] = useState<ScopedToken[] | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    loadConfig(token, controller.signal)
      .then((next) => {
        setView(next)
        setDrafts(draftsFrom(next))
      })
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setError(errorText(reason))
      })
    loadScopedTokens(token, controller.signal)
      .then((next) => setScopedTokens(next.tokens ?? []))
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setScopedTokens(null)
      })
    return () => controller.abort()
  }, [token])

  function patchDraft(kind: string, field: string, value: string) {
    setDrafts((current) => ({ ...current, [kind]: { ...current[kind], [field]: value } }))
  }

  async function onSave(kind: ConfigKind): Promise<boolean> {
    const draft = drafts[kind.kind] ?? draftFrom(kind)
    const name = (kind.multiple ? draft.name : kind.profiles[0]?.name || 'default').trim()
    const publicFields: Record<string, string | number | boolean> = {}
    for (const field of kind.public_fields) {
      const raw = (draft[field.name] ?? '').trim()
      if (field.input === 'bool') {
        // 空 = 保持后端默认, 不写入
        if (raw === 'true') publicFields[field.name] = true
        else if (raw === 'false') publicFields[field.name] = false
        continue
      }
      if (field.input === 'int' || field.input === 'float') {
        if (!raw && field.optional) continue
        const value = Number(raw)
        if (!Number.isFinite(value)) {
          setError(`${field.label}要是数字`)
          return false
        }
        if (field.input === 'int' && !Number.isInteger(value)) {
          setError(`${field.label}要是整数`)
          return false
        }
        // 声明了范围的按范围校验, 没声明的沿用原来的非负约定
        if (field.low !== undefined && value < field.low) {
          setError(`${field.label}不能小于 ${field.low}`)
          return false
        }
        if (field.high !== undefined && value > field.high) {
          setError(`${field.label}不能大于 ${field.high}`)
          return false
        }
        if (field.low === undefined && value < 0) {
          setError(`${field.label}要是整数`)
          return false
        }
        publicFields[field.name] = value
        continue
      }
      if (!raw && field.optional) continue
      publicFields[field.name] = raw
    }
    // 密钥只写入不覆盖: 留空表示不变
    const secret: Record<string, string> = {}
    for (const field of kind.secret_fields) {
      const value = draft[field.name] ?? ''
      if (value) secret[field.name] = value
    }
    setBusy(true)
    try {
      const next = await saveConfig(
        { kind: kind.kind, name, public: publicFields, secret, select: true },
        token,
      )
      setView(next)
      setDrafts(draftsFrom(next))
      setNotice(
        next.restart_required === false
          ? '已保存，已生效。密钥不会再显示出来。'
          : '已保存。重启服务后才会使用。密钥不会再显示出来。',
      )
      setError(null)
      return true
    } catch (reason) {
      if (!isAbort(reason)) setError(errorText(reason))
      return false
    } finally {
      setBusy(false)
    }
  }

  const missing = (view?.missing ?? []).map((item) => MISSING[item] ?? item).join('、')
  const kinds = view ? view.kinds.filter((kind) => !MOVED.has(kind.kind)) : []
  const locked = !view?.key_ready || busy

  return (
    <div className="page">
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      {view && !view.available ? (
        <Banner tone="bad" text={missing ? `还不能提供记忆服务，缺少${missing}。` : '还不能提供记忆服务。'} />
      ) : null}
      {view && !view.key_ready ? (
        <Banner
          tone="bad"
          text="还没有解密密钥。部署时先运行 python -m app.migrate_secrets，它会生成 data/secrets.key 并把 .env 里的密钥迁入数据库。"
        />
      ) : null}
      {!view && !error ? <p className="empty">正在读取…</p> : null}

      {view ? (
        <div className="table-wrap-new">
          <table className="models-table config-page-table">
            <thead>
              <tr>
                <th>名称</th>
                <th>当前配置</th>
                <th style={{ textAlign: 'right' }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {kinds.map((kind) => (
                <Fragment key={kind.kind}>
                  <tr>
                    <td>
                      {kind.label}
                      {kind.required ? '（必填）' : ''}
                    </td>
                    <td className="muted-cell">{kindSummary(kind)}</td>
                    <td style={{ textAlign: 'right' }}>
                      <div className="row-actions">
                        <Button
                          size="sm"
                          disabled={locked}
                          onClick={() => {
                            setDrafts((current) => ({
                              ...current,
                              [kind.kind]: current[kind.kind] ?? draftFrom(kind),
                            }))
                            setOpenKind(kind)
                          }}
                        >
                          查看
                        </Button>
                      </div>
                    </td>
                  </tr>
                  {kind.kind === 'access' ? (
                    <tr>
                      <td>分权限令牌</td>
                      <td className="muted-cell">{scopedTokenSummary(scopedTokens)}</td>
                      <td style={{ textAlign: 'right' }}>
                        <div className="row-actions">
                          <Button size="sm" disabled={busy} onClick={() => setOpenTokens(true)}>
                            查看
                          </Button>
                        </div>
                      </td>
                    </tr>
                  ) : null}
                </Fragment>
              ))}
              {kinds.some((kind) => kind.kind === 'access') ? null : (
                <tr>
                  <td>分权限令牌</td>
                  <td className="muted-cell">{scopedTokenSummary(scopedTokens)}</td>
                  <td style={{ textAlign: 'right' }}>
                    <div className="row-actions">
                      <Button size="sm" disabled={busy} onClick={() => setOpenTokens(true)}>
                        查看
                      </Button>
                    </div>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      ) : null}

      {openKind ? (
        <SettingsModal
          kind={openKind}
          draft={drafts[openKind.kind] ?? draftFrom(openKind)}
          locked={locked}
          onChange={(field, value) => patchDraft(openKind.kind, field, value)}
          onSave={() => onSave(openKind)}
          onClose={() => setOpenKind(null)}
        />
      ) : null}

      {openTokens ? (
        <ScopedTokensPanel
          onClose={() => {
            setOpenTokens(false)
            const controller = new AbortController()
            loadScopedTokens(token, controller.signal)
              .then((next) => setScopedTokens(next.tokens ?? []))
              .catch((reason: unknown) => {
                if (!isAbort(reason)) setScopedTokens(null)
              })
          }}
        />
      ) : null}
    </div>
  )
}
