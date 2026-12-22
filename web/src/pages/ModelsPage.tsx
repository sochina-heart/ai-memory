import { useMemo, useState } from 'react'
import { deleteConfig, saveConfig, selectConfig, type ConfigKind, type ConfigProfile } from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { ConfirmDialog } from '../components/ConfirmDialog.tsx'
import { useConnectionTest } from '../components/ConnectionTest.tsx'
import { ConfigFormModal, FormField, SwitchField } from '../components/config/ConfigForm.tsx'
import { ConfigRowActions } from '../components/config/ConfigRowActions.tsx'
import { ConfigTable, DefaultCell, TypeBadge } from '../components/config/ConfigTable.tsx'
import { ConfigToolbar } from '../components/config/ConfigToolbar.tsx'
import { HoverText } from '../components/HoverText.tsx'
import { Select } from '../components/ui/Select.tsx'
import { validateName, type Draft } from '../components/config/form.ts'
import { useConfig } from '../use-config.ts'

type ModelKindKey = 'llm' | 'embedding' | 'rerank'

const KIND_META: Record<ModelKindKey, { label: string; short: string }> = {
  llm: { label: 'LLM', short: 'LLM' },
  embedding: { label: 'EMBEDDING', short: 'EMB' },
  rerank: { label: 'RERANK', short: 'RR' },
}

function blank(): Draft {
  return { name: '', model: '', base_url: '', dims: '', api_key: '' }
}

function profileToDraft(profile: ConfigProfile, embedding: boolean): Draft {
  return {
    name: profile.name,
    model: String(profile.public.model ?? ''),
    base_url: String(profile.public.base_url ?? ''),
    dims: embedding ? String(profile.public.dims ?? '') : '',
    api_key: '', // 密钥不回显
  }
}

type Row = {
  kind: ConfigKind
  profile: ConfigProfile
}

/* ---------- 新增/编辑 Modal ---------- */

function ModelFormModal({
  initialKind,
  editing,
  locked,
  token,
  availableKinds,
  onClose,
  onSubmit,
}: {
  initialKind: ConfigKind | null // null = 新增, 用户在 Modal 内选类型
  editing: ConfigProfile | null
  locked: boolean
  token: string
  availableKinds: ConfigKind[]
  onClose: () => void
  onSubmit: (
    kind: ConfigKind,
    draft: Draft,
    asDefault: boolean,
    forEval: boolean,
  ) => Promise<boolean>
}) {
  const isNew = !editing
  // 新增默认类型 LLM, 直接展示完整表单; 编辑时固定为原类型
  const [kindKey, setKindKey] = useState<ModelKindKey>(
    initialKind ? (initialKind.kind as ModelKindKey) : 'llm',
  )

  const kind: ConfigKind = useMemo(() => {
    const found = availableKinds.find((item) => item.kind === kindKey)
    if (found) return found
    return {
      kind: kindKey,
      label: KIND_META[kindKey].label,
      multiple: true,
      required: false,
      public_fields: [],
      secret_fields: [],
      profiles: [],
    }
  }, [kindKey, availableKinds])

  const embedding = kind.kind === 'embedding'
  const [draft, setDraft] = useState<Draft>(
    editing ? profileToDraft(editing, embedding) : blank(),
  )
  // 编辑已在服役的默认配置时, 开关直接打开
  const [asDefault, setAsDefault] = useState(
    editing ? editing.selected : kind.profiles.length === 0,
  )
  const [forEval, setForEval] = useState(
    editing ? editing.public.eval_generate === true : false,
  )
  const [submitting, setSubmitting] = useState(false)
  const { states, run: runTest } = useConnectionTest(token)

  function testPayload() {
    const publicFields: Record<string, string | number> = {
      model: draft.model.trim(),
      base_url: draft.base_url.trim(),
    }
    if (embedding && draft.dims.trim()) publicFields.dims = Number(draft.dims)
    const secret: Record<string, string> = {}
    if (draft.api_key.trim()) secret.api_key = draft.api_key.trim()
    return {
      kind: kind.kind,
      ...(editing ? { name: editing.name } : {}),
      public: publicFields,
      secret,
    }
  }

  function patch(field: string, value: string) {
    setDraft((current) => ({ ...current, [field]: value }))
  }

  function onKindChange(next: ModelKindKey) {
    setKindKey(next)
    setDraft(blank())
    const nextKind = availableKinds.find((item) => item.kind === next)
    setAsDefault(!nextKind || nextKind.profiles.length === 0)
    setForEval(false)
  }

  async function submit() {
    const nameError = validateName(draft.name.trim())
    if (nameError) {
      alert(nameError)
      return
    }
    if (!draft.model.trim() || !draft.base_url.trim()) {
      alert('模型和接口地址都要填写')
      return
    }
    if (embedding && !Number.isInteger(Number(draft.dims))) {
      alert('向量维度要是 1 到 8192 的整数')
      return
    }
    if (!draft.api_key && isNew) {
      alert('密钥要填写。编辑时密钥留空表示不变。')
      return
    }
    setSubmitting(true)
    const ok = await onSubmit(kind, draft, asDefault, kind.kind === 'llm' && forEval)
    setSubmitting(false)
    if (ok) onClose()
  }

  return (
    <ConfigFormModal
      title={editing ? `编辑 ${editing.name}` : '新增模型'}
      locked={locked}
      submitting={submitting}
      onClose={onClose}
      onSubmit={submit}
      onTest={() => void runTest('modal', testPayload())}
      testState={states.modal}
    >
      <FormField label="类型">
        {isNew ? (
          <Select
            value={kindKey}
            ariaLabel="类型"
            onChange={(next) => onKindChange(next as ModelKindKey)}
            options={[
              { value: 'llm', label: 'LLM' },
              { value: 'embedding', label: 'EMBEDDING' },
              { value: 'rerank', label: 'RERANK' },
            ]}
          />
        ) : (
          <TypeBadge tone={kindKey}>{KIND_META[kindKey].label}</TypeBadge>
        )}
      </FormField>

      <FormField
        label="名字"
        hint={isNew ? '以字母或数字开头，可包含字母、数字、点、下划线和连字符' : undefined}
      >
        <input
          value={draft.name}
          disabled={locked || !isNew}
          onChange={(event) => patch('name', event.target.value)}
          placeholder="例如 my-llm-01"
        />
      </FormField>

      <FormField label="模型">
        <input
          value={draft.model}
          disabled={locked}
          onChange={(event) => patch('model', event.target.value)}
          placeholder={embedding ? '例如 BAAI/bge-m3' : '例如 deepseek-chat'}
        />
      </FormField>

      {embedding ? (
        <FormField label="向量维度">
          <input
            inputMode="numeric"
            value={draft.dims}
            disabled={locked}
            onChange={(event) => patch('dims', event.target.value)}
            placeholder="例如 2048"
          />
        </FormField>
      ) : null}

      <FormField label="接口地址" wide>
        <input
          value={draft.base_url}
          disabled={locked}
          onChange={(event) => patch('base_url', event.target.value)}
          placeholder="https://api.example.com/v1"
        />
      </FormField>

      <FormField
        label="密钥"
        wide
        hint={isNew ? '密钥保存后不会再回显' : '密钥留空表示不变'}
      >
        <input
          type="password"
          autoComplete="new-password"
          value={draft.api_key}
          disabled={locked}
          onChange={(event) => patch('api_key', event.target.value)}
          placeholder="sk-..."
        />
      </FormField>

      <SwitchField
        label="默认"
        checked={asDefault}
        disabled={locked}
        onChange={setAsDefault}
      />

      {kind.kind === 'llm' ? (
        <>
          <SwitchField
            label="测评造题"
            checked={forEval}
            disabled={locked}
            onChange={setForEval}
          />
          <p className="muted-hint span-2 eval-switch-hint">
            只给造题脚本用。勾上后，其他语言模型的这项会取消，默认模型不变。
          </p>
        </>
      ) : null}
    </ConfigFormModal>
  )
}

/* ---------- 主页面 ---------- */

export function ModelsPage() {
  const { token, view, error, notice, setNotice, busy, run } = useConfig()
  const { states, run: runTest } = useConnectionTest(token)
  const locked = !view?.key_ready || busy
  const kinds = useMemo(
    () =>
      (view?.kinds ?? []).filter(
        (item) => item.kind === 'llm' || item.kind === 'embedding' || item.kind === 'rerank',
      ),
    [view?.kinds],
  )

  // 合并成一个统一的行列表
  const rows: Row[] = useMemo(() => {
    const out: Row[] = []
    for (const kind of kinds) {
      for (const profile of kind.profiles) {
        out.push({ kind, profile })
      }
    }
    return out
  }, [kinds])

  const [search, setSearch] = useState('')
  const [typeFilter, setTypeFilter] = useState<'' | ModelKindKey>('')

  // Modal 状态
  const [modalOpen, setModalOpen] = useState(false)
  const [editingRow, setEditingRow] = useState<Row | null>(null)
  const [confirmingRow, setConfirmingRow] = useState<Row | null>(null)
  const [deletingRow, setDeletingRow] = useState<Row | null>(null)

  // 前端过滤：搜索 + 类型
  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase()
    return rows.filter((row) => {
      if (typeFilter && row.kind.kind !== typeFilter) return false
      if (!q) return true
      return (
        row.profile.name.toLowerCase().includes(q) ||
        String(row.profile.public.model ?? '').toLowerCase().includes(q)
      )
    })
  }, [rows, search, typeFilter])

  function onSearch(value: string) {
    setSearch(value)
  }

  function onTypeFilter(value: '' | ModelKindKey) {
    setTypeFilter(value)
  }

  function openNew() {
    setEditingRow(null)
    setModalOpen(true)
  }

  function openEdit(row: Row) {
    setEditingRow(row)
    setModalOpen(true)
  }

  function closeModal() {
    setModalOpen(false)
    setEditingRow(null)
  }

  async function onSelect(kind: string, name: string) {
    await run(
      () => selectConfig(kind, name, token),
      kind === 'embedding'
        ? '已设为默认。接口地址和密钥立即生效；模型或维度变化需重启并重建向量。'
        : '已设为默认，已生效。',
    )
  }

  async function onSave(kind: ConfigKind, draft: Draft, asDefault: boolean, forEval: boolean) {
    const publicFields: Record<string, string | number | boolean> = {
      model: draft.model.trim(),
      base_url: draft.base_url.trim(),
    }
    if (kind.kind === 'embedding') publicFields.dims = Number(draft.dims)
    if (kind.kind === 'llm' && forEval) publicFields.eval_generate = true

    const hasSecret = !!draft.api_key.trim()
    const secret = hasSecret ? { api_key: draft.api_key } : undefined

    return run(
      () =>
        saveConfig(
          {
            kind: kind.kind,
            name: draft.name.trim(),
            public: publicFields,
            secret,
            select: asDefault,
          },
          token,
        ),
      asDefault
        ? kind.kind === 'embedding'
          ? '已保存并设为默认。接口地址和密钥立即生效；模型或维度变化需重启并重建向量。密钥不会再显示出来。'
          : '已保存并设为默认，已生效。密钥不会再显示出来。'
        : hasSecret
          ? '已保存。密钥不会再显示出来。'
          : '已保存。密钥未改动。',
    )
  }

  return (
    <div className="page">
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      {view && !view.key_ready ? (
        <Banner
          tone="bad"
          text="还没有解密密钥。部署时先运行 python -m app.migrate_secrets，它会生成 data/secrets.key 并把 .env 里的密钥迁入数据库。"
        />
      ) : null}
      {!view && !error ? <p className="empty">正在读取…</p> : null}

      {view ? (
        <ConfigToolbar
          search={search}
          onSearch={onSearch}
          placeholder="搜索名字或模型…"
          filters={
            <Select
              value={typeFilter}
              ariaLabel="按类型筛选"
              onChange={(next) => onTypeFilter(next as '' | ModelKindKey)}
              options={[
                { value: '', label: '全部类型' },
                { value: 'llm', label: 'LLM' },
                { value: 'embedding', label: 'EMBEDDING' },
                { value: 'rerank', label: 'RERANK' },
              ]}
            />
          }
          onAdd={openNew}
          addDisabled={locked}
        />
      ) : null}

      {view ? (
        <ConfigTable
          columns={[
            { key: 'kind', label: '类型' },
            { key: 'name', label: '名字' },
            { key: 'model', label: '模型' },
            { key: 'base_url', label: '接口地址', className: 'url-col' },
            { key: 'dims', label: '维度' },
            { key: 'default', label: '默认', className: 'default-col' },
            { key: 'eval', label: '测评造题' },
            { key: 'actions', label: '操作', align: 'right' },
          ]}
          rows={filtered.map((row) => {
            const embedding = row.kind.kind === 'embedding'
            const key = `${row.kind.kind}:${row.profile.name}`
            return {
              key,
              selected: row.profile.selected,
              cells: [
                <TypeBadge tone={row.kind.kind as ModelKindKey}>
                  {KIND_META[row.kind.kind as ModelKindKey]?.short ?? row.kind.kind.toUpperCase()}
                </TypeBadge>,
                <span className="mono" title={row.profile.name}>{row.profile.name}</span>,
                <span title={String(row.profile.public.model ?? '') || undefined}>
                  {row.profile.public.model ?? ''}
                </span>,
                <HoverText className="mono url-cell" text={String(row.profile.public.base_url ?? '')}>
                  {String(row.profile.public.base_url ?? '')}
                </HoverText>,
                embedding && row.profile.public.dims != null ? (
                  <span className="dim-tag">{row.profile.public.dims}</span>
                ) : (
                  <span className="muted-cell">—</span>
                ),
                <DefaultCell
                  selected={row.profile.selected}
                  locked={locked}
                  onSetDefault={
                    row.profile.selected
                      ? undefined
                      : () => setConfirmingRow(row)
                  }
                />,
                row.kind.kind === 'llm' && row.profile.public.eval_generate === true ? (
                  <span className="eval-badge">造题</span>
                ) : (
                  <span className="muted-cell">—</span>
                ),
              ],
              actions: (
                <ConfigRowActions
                  locked={locked}
                  testState={states[key]}
                  onTest={() => void runTest(key, { kind: row.kind.kind, name: row.profile.name })}
                  onEdit={() => openEdit(row)}
                  onDelete={
                    row.profile.selected
                      ? undefined
                      : () => setDeletingRow(row)
                  }
                />
              ),
            }
          })}
          emptyText="还没有任何配置，点右上角「新增」开始吧"
          filtered={search.trim() !== '' || typeFilter !== ''}
          resetKey={`${search}|${typeFilter}`}
          tableClassName="models-config-table"
        />
      ) : null}

      {modalOpen ? (
        <ModelFormModal
          initialKind={editingRow ? editingRow.kind : null}
          editing={editingRow?.profile ?? null}
          locked={locked}
          token={token}
          availableKinds={kinds}
          onClose={closeModal}
          onSubmit={onSave}
        />
      ) : null}

      {confirmingRow ? (
        <ConfirmDialog
          title={`将「${confirmingRow.profile.name}」设为默认？`}
          body="设为默认后，原先的默认配置会被取消。"
          confirmLabel="设为默认"
          busy={locked}
          onConfirm={async () => {
            await onSelect(confirmingRow.kind.kind, confirmingRow.profile.name)
            setConfirmingRow(null)
          }}
          onCancel={() => setConfirmingRow(null)}
        />
      ) : null}

      {deletingRow ? (
        <ConfirmDialog
          title={`删除「${deletingRow.profile.name}」？`}
          body="配置会标记为删除并从列表移除，界面不能恢复。"
          confirmLabel="删除"
          danger
          busy={locked}
          onConfirm={async () => {
            const ok = await run(
              () => deleteConfig(deletingRow.kind.kind, deletingRow.profile.name, token),
              '已删除。',
            )
            if (ok) setDeletingRow(null)
          }}
          onCancel={() => setDeletingRow(null)}
        />
      ) : null}
    </div>
  )
}
