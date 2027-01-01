import { useMemo, useState } from 'react'
import { deleteConfig, saveConfig, selectConfig, type ConfigField, type ConfigKind, type ConfigProfile } from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { ConfirmDialog } from '../components/ConfirmDialog.tsx'
import { useConnectionTest } from '../components/ConnectionTest.tsx'
import { ConfigFormModal, FormField, SwitchField } from '../components/config/ConfigForm.tsx'
import { ConfigRowActions } from '../components/config/ConfigRowActions.tsx'
import { ConfigTable, DefaultCell } from '../components/config/ConfigTable.tsx'
import { ConfigToolbar } from '../components/config/ConfigToolbar.tsx'
import { Tag } from '../components/ui/Tag.tsx'
import { Select } from '../components/ui/Select.tsx'
import { buildPayload, isWideField, validateName, type Draft } from '../components/config/form.ts'
import { useConfig } from '../use-config.ts'

const LEGACY = ['s3', 'ftp', 'webdav'] as const

function applies(field: ConfigField, provider: string): boolean {
  return !field.providers?.length || field.providers.includes(provider)
}

function defaultValue(field: ConfigField, provider: string): string {
  if (field.name === 'secondary') return 'false'
  if (field.input === 'bool') {
    if (field.name === 'path_style') return provider === 's3' ? 'false' : 'true'
    return 'true'
  }
  if (field.name === 'region') return 'us-east-1'
  if (field.name === 'prefix') return 'ai-memory'
  if (field.name === 'port') return '21'
  if (field.name === 'directory') return '/'
  return ''
}

function blank(kind: ConfigKind, provider: string): Draft {
  const draft: Draft = { name: '', provider }
  for (const field of [...kind.public_fields, ...kind.secret_fields]) {
    if (field.name === 'provider' || !applies(field, provider)) continue
    draft[field.name] = defaultValue(field, provider)
  }
  return draft
}

function profileToDraft(profile: ConfigProfile, kind: ConfigKind): Draft {
  const provider = String(profile.public.provider ?? kind.providers?.[0]?.id ?? 's3')
  const draft: Draft = { name: profile.name, provider }
  for (const field of kind.public_fields) {
    if (field.name === 'provider') continue
    const raw = profile.public[field.name]
    if (field.input === 'bool') {
      if (field.name === 'secondary') draft[field.name] = raw === true ? 'true' : 'false'
      else draft[field.name] = raw === false ? 'false' : 'true'
    }
    else draft[field.name] = raw === undefined || raw === null ? '' : String(raw)
  }
  for (const field of kind.secret_fields) draft[field.name] = '' // 密钥不回显
  return draft
}

function providerLabel(kind: ConfigKind, id: string): string {
  return kind.providers?.find((item) => item.id === id)?.label ?? id
}

function address(profile: ConfigProfile): string {
  const pub = profile.public
  const provider = String(pub.provider ?? '')
  if (provider === 'ftp') return `${pub.host ?? ''}:${pub.port ?? 21}${pub.directory ?? ''}`
  if (provider === 'webdav') return String(pub.url ?? '')
  return `${pub.endpoint ?? ''} / ${pub.bucket ?? ''}`
}

/* ---------- 新增/编辑 Modal ---------- */

function StorageFormModal({
  kind,
  editing,
  locked,
  token,
  forceDefault,
  onClose,
  onSubmit,
}: {
  kind: ConfigKind
  editing: ConfigProfile | null
  locked: boolean
  token: string
  forceDefault: boolean
  onClose: () => void
  onSubmit: (draft: Draft, asDefault: boolean) => Promise<boolean>
}) {
  const isNew = !editing
  const firstProvider = kind.providers?.[0]?.id ?? 's3'
  const [draft, setDraft] = useState<Draft>(
    editing ? profileToDraft(editing, kind) : blank(kind, firstProvider),
  )
  const [asDefault, setAsDefault] = useState(editing ? editing.selected : forceDefault)
  const [submitting, setSubmitting] = useState(false)
  const { states, run: runTest } = useConnectionTest(token)

  const provider = draft.provider || firstProvider
  const matchProvider = (field: ConfigField) => applies(field, provider)

  function testPayload() {
    const built = buildPayload(kind, draft, { mode: 'test', applies: matchProvider })
    return {
      kind: 'storage',
      ...(editing ? { name: editing.name } : {}),
      public: built.ok ? built.payload.public : {},
      secret: built.ok ? built.payload.secret : {},
    }
  }

  function patch(field: string, value: string) {
    setDraft((current) => ({ ...current, [field]: value }))
  }

  function changeProvider(next: string) {
    setDraft((current) => {
      const filled = blank(kind, next)
      filled.name = current.name
      return filled
    })
  }

  const publicShort = kind.public_fields.filter(
    (field) =>
      field.name !== 'provider' &&
      field.input !== 'bool' &&
      matchProvider(field) &&
      !isWideField(field.name, field.label),
  )
  const secretShort = kind.secret_fields.filter(
    (field) => matchProvider(field) && !isWideField(field.name, field.label),
  )
  const publicWide = kind.public_fields.filter(
    (field) =>
      field.name !== 'provider' &&
      field.input !== 'bool' &&
      matchProvider(field) &&
      isWideField(field.name, field.label),
  )
  const secretWide = kind.secret_fields.filter(
    (field) => matchProvider(field) && isWideField(field.name, field.label),
  )
  const switches = kind.public_fields.filter(
    (field) => field.input === 'bool' && matchProvider(field),
  )

  async function submit() {
    setSubmitting(true)
    const ok = await onSubmit(draft, asDefault)
    setSubmitting(false)
    if (ok) onClose()
  }

  return (
    <ConfigFormModal
      title={isNew ? '新增对象存储' : `编辑 ${editing?.name ?? ''}`}
      locked={locked}
      submitting={submitting}
      onClose={onClose}
      onSubmit={submit}
      onTest={() => void runTest('modal', testPayload())}
      testState={states.modal}
    >
      <FormField label="名字">
        <input
          value={draft.name}
          disabled={locked || !isNew}
          onChange={(event) => patch('name', event.target.value)}
          placeholder="例如 backup-01"
        />
      </FormField>

      <FormField label="实现">
        <Select
          value={provider}
          ariaLabel="实现"
          disabled={locked}
          onChange={changeProvider}
          options={(kind.providers ?? []).map((item) => ({ value: item.id, label: item.label }))}
        />
      </FormField>

      {publicShort.map((field) => (
        <FormField key={field.name} label={field.label}>
          <input
            value={draft[field.name] ?? ''}
            disabled={locked}
            inputMode={field.input === 'int' ? 'numeric' : undefined}
            placeholder={field.optional ? '可留空' : undefined}
            onChange={(event) => patch(field.name, event.target.value)}
          />
        </FormField>
      ))}

      {secretShort.map((field) => (
        <FormField key={field.name} label={field.label}>
          <input
            type="password"
            autoComplete="new-password"
            value={draft[field.name] ?? ''}
            disabled={locked}
            onChange={(event) => patch(field.name, event.target.value)}
          />
        </FormField>
      ))}

      {publicWide.map((field) => (
        <FormField key={field.name} label={field.label} wide>
          <input
            value={draft[field.name] ?? ''}
            disabled={locked}
            onChange={(event) => patch(field.name, event.target.value)}
            placeholder={field.optional ? '可留空' : 'https://'}
          />
        </FormField>
      ))}

      {secretWide.map((field) => (
        <FormField key={field.name} label={field.label} wide>
          <input
            type="password"
            autoComplete="new-password"
            value={draft[field.name] ?? ''}
            disabled={locked}
            onChange={(event) => patch(field.name, event.target.value)}
          />
        </FormField>
      ))}

      {/* 开关类字段统一排在输入框之后 */}
      {switches.map((field) => (
        <SwitchField
          key={field.name}
          label={field.label}
          checked={
            field.name === 'secondary'
              ? !asDefault && draft[field.name] === 'true'
              : draft[field.name] !== 'false'
          }
          disabled={locked || (field.name === 'secondary' && asDefault)}
          onChange={(checked) =>
            patch(field.name, checked ? 'true' : 'false')
          }
        />
      ))}

      <SwitchField
        label="默认"
        checked={asDefault}
        disabled={locked || forceDefault}
        onChange={setAsDefault}
      />
    </ConfigFormModal>
  )
}

/* ---------- 主页面 ---------- */

export function StoragePage() {
  const { token, view, error, setError, notice, setNotice, busy, run } = useConfig()
  const { states, run: runTest } = useConnectionTest(token)
  const kind = view?.kinds.find((item) => item.kind === 'storage')
  const legacy = (view?.kinds ?? []).filter(
    (item) => LEGACY.includes(item.kind as (typeof LEGACY)[number]) && item.profiles.length > 0,
  )
  const locked = !view?.key_ready || busy
  const legacySelected = legacy.some((item) => item.profiles.some((profile) => profile.selected))
  const profiles = kind?.profiles ?? []
  const forceDefault = profiles.length === 0 && !legacySelected

  const [search, setSearch] = useState('')
  const [modalOpen, setModalOpen] = useState(false)
  const [editing, setEditing] = useState<ConfigProfile | null>(null)
  const [deleting, setDeleting] = useState<ConfigProfile | null>(null)

  const filtered = useMemo(() => {
    if (!kind) return []
    const q = search.trim().toLowerCase()
    if (!q) return kind.profiles
    return kind.profiles.filter((profile) => {
      const text = [
        profile.name,
        providerLabel(kind, String(profile.public.provider ?? '')),
        address(profile),
      ]
        .join(' ')
        .toLowerCase()
      return text.includes(q)
    })
  }, [kind, search])

  async function save(draft: Draft, asDefault: boolean) {
    if (!kind) return false
    const name = draft.name.trim()
    const nameError = validateName(name)
    if (nameError) {
      setError(nameError)
      return false
    }

    const effectiveDraft = asDefault ? { ...draft, secondary: 'false' } : draft
    const built = buildPayload(kind, effectiveDraft, {
      editing: !!editing,
      applies: (field) => applies(field, effectiveDraft.provider),
    })
    if (!built.ok) {
      setError(built.error)
      return false
    }

    return run(
      () =>
        saveConfig(
          {
            kind: 'storage',
            name,
            public: built.payload.public,
            secret: built.payload.secret,
            select: asDefault,
          },
          token,
        ),
      asDefault
        ? '已保存并设为默认。重启服务后才会使用。密钥不会再显示出来。'
        : '已保存。密钥不会再显示出来。',
    )
  }

  return (
    <div className="page">
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      {view && !view.key_ready ? (
        <Banner
          tone="bad"
          text="还没有解密密钥，先运行 python -m app.migrate_secrets。"
        />
      ) : null}
      {!view && !error ? <p className="empty">正在读取…</p> : null}

      {kind ? (
        <section className="config-block">
          <ConfigToolbar
            search={search}
            onSearch={setSearch}
            placeholder="搜索名字或地址…"
            onAdd={() => {
              setEditing(null)
              setModalOpen(true)
            }}
            addDisabled={locked}
          />

          <ConfigTable
            columns={[
              { key: 'name', label: '名字' },
              { key: 'provider', label: '实现' },
              { key: 'address', label: '地址' },
              { key: 'role', label: '角色' },
              { key: 'default', label: '默认' },
              { key: 'actions', label: '操作', align: 'right' },
            ]}
            rows={filtered.map((profile) => ({
              key: profile.name,
              selected: profile.selected,
              cells: [
                <span className="mono">{profile.name}</span>,
                <Tag>{providerLabel(kind, String(profile.public.provider ?? ''))}</Tag>,
                address(profile) || '—',
                <Tag>
                  {profile.selected
                    ? '主'
                    : profile.public.secondary === true
                      ? '从'
                      : '—'}
                </Tag>,
                <DefaultCell
                  selected={profile.selected}
                  locked={locked}
                  onSetDefault={
                    profile.selected
                      ? undefined
                      : () =>
                          void run(
                            () => selectConfig('storage', profile.name, token),
                            '已设为默认。重启服务后才会改用这一条。',
                          )
                  }
                />,
              ],
              actions: (
                <ConfigRowActions
                  locked={locked}
                  testState={states[profile.name]}
                  onTest={() => void runTest(profile.name, { kind: 'storage', name: profile.name })}
                  onEdit={() => {
                    setEditing(profile)
                    setModalOpen(true)
                  }}
                  onDelete={
                    profile.selected
                      ? undefined
                      : () => setDeleting(profile)
                  }
                />
              ),
            }))}
            emptyText="还没有对象存储。"
            filtered={profiles.length > 0 && search.trim() !== ''}
            resetKey={search}
          />

          {modalOpen ? (
            <StorageFormModal
              kind={kind}
              editing={editing}
              locked={locked}
              token={token}
              forceDefault={forceDefault}
              onClose={() => {
                setModalOpen(false)
                setEditing(null)
              }}
              onSubmit={save}
            />
          ) : null}

          {deleting ? (
            <ConfirmDialog
              title={`删除「${deleting.name}」？`}
              body="配置会标记为删除并从列表移除，界面不能恢复。"
              confirmLabel="删除"
              danger
              busy={locked}
              onConfirm={async () => {
                const ok = await run(
                  () => deleteConfig('storage', deleting.name, token),
                  '已删除。重启服务后生效。',
                )
                if (ok) setDeleting(null)
              }}
              onCancel={() => setDeleting(null)}
            />
          ) : null}
        </section>
      ) : null}
    </div>
  )
}
