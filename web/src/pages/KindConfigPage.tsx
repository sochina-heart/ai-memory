import { useEffect, useMemo, useState } from 'react'
import {
  deleteConfig,
  errorText,
  isAbort,
  loadParserSchedules,
  runParser,
  saveConfig,
  selectConfig,
  type ConfigField,
  type ConfigKind,
  type ConfigProfile,
  type ConfigView,
  type ParserLastRun,
  type ParserSchedule,
} from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { ConfirmDialog } from '../components/ConfirmDialog.tsx'
import { useConnectionTest } from '../components/ConnectionTest.tsx'
import { ConfigFormModal, FormField, SwitchField } from '../components/config/ConfigForm.tsx'
import { ConfigRowActions } from '../components/config/ConfigRowActions.tsx'
import {
  ConfigTable,
  DefaultCell,
  TypeBadge,
  type ConfigColumn,
} from '../components/config/ConfigTable.tsx'
import { ConfigToolbar } from '../components/config/ConfigToolbar.tsx'
import { Select } from '../components/ui/Select.tsx'
import { Tag, type TagTone } from '../components/ui/Tag.tsx'
import { formatElapsed, formatStamp } from '../format.ts'
import {
  buildPayload,
  isWideField,
  profileToDraft,
  validateName,
  type Draft,
} from '../components/config/form.ts'
import { useConfig } from '../use-config.ts'

const URL_BACKENDS = new Set(['redis', 'garnet', 'nats'])
// 这些 kind 保存或设为默认后后端会立刻切换，不用重启
const LIVE_KINDS = new Set(['cache', 'redis', 'garnet', 'queue', 'nats', 'parser'])
const QUEUE_KINDS = new Set(['queue', 'nats'])

function parserSaveMessage(mode: unknown, runAt: unknown): string {
  const clock = typeof runAt === 'string' ? runAt.trim().slice(0, 5) : ''
  if (mode === 'now') {
    return '已保存。正在扫描这一条目录。文件有改动才会重新解析，没改过的跳过。'
  }
  if (mode === 'once' && clock) {
    return clockStillAhead(clock)
      ? `已保存。今天 ${clock} 执行一次，跑完不再重复。文件有改动才会重新解析，没改过的跳过。`
      : `已保存。今天的 ${clock} 已过，明天这个时刻执行一次。文件有改动才会重新解析，没改过的跳过。`
  }
  if (clock && (mode === 'daily' || mode === '' || mode == null)) {
    return `已保存。每天 ${clock} 自动扫描。文件有改动才会重新解析，没改过的跳过。`
  }
  return '已保存。没有填写执行时间，不会自动扫描。点「立即解析」才会跑。'
}

function clockStillAhead(hhmm: string): boolean {
  const [hour, minute] = hhmm.split(':').map((part) => Number(part))
  if (!Number.isInteger(hour) || !Number.isInteger(minute)) return false
  const now = new Date()
  return now.getHours() * 60 + now.getMinutes() < hour * 60 + minute
}

function liveSaveMessage(kind: string): string {
  if (kind === 'parser') return '已保存。到点会自动扫描这一条目录。'
  return QUEUE_KINDS.has(kind)
    ? '已保存并设为默认，新任务立即使用，旧队列排空后完成切换。密钥不会再显示出来。'
    : '已保存并设为默认，已生效。密钥不会再显示出来。'
}

function liveSelectMessage(kind: string): string {
  if (kind === 'parser') return '已设为默认，下一次扫描使用新策略和目录。'
  return QUEUE_KINDS.has(kind)
    ? '已设为默认，新任务立即使用，旧队列排空后完成切换。'
    : '已设为默认，已生效。'
}

function blank(kind: ConfigKind, multi: boolean): Draft {
  const draft: Draft = { name: multi ? '' : kind.profiles[0]?.name || 'default' }
  for (const field of kind.public_fields) {
    if (field.name === 'run_mode' && field.choices?.includes('daily')) {
      draft.run_mode = 'daily'
      continue
    }
    draft[field.name] = field.choices?.[0] ?? (field.input === 'bool' ? '' : '')
  }
  for (const field of kind.secret_fields) draft[field.name] = ''
  return draft
}

function needsUrl(draft: Draft): boolean {
  return !draft.backend || URL_BACKENDS.has(draft.backend)
}

// 按字段定义把值转成表格里展示的文字
function fieldText(field: ConfigField, value: unknown): string {
  if (value === undefined || value === null || value === '') {
    return field.name === 'suffixes' ? 'md' : '—'
  }
  if (field.choices?.length) return field.choice_labels?.[String(value)] ?? String(value)
  if (typeof value === 'boolean') return value ? '是' : '否'
  return String(value)
}

function isParserOpen(last: ParserLastRun | null | undefined): boolean {
  return last?.status === 'queued' || last?.status === 'running'
}

function parserOutcome(last: ParserLastRun): { label: string; tone: TagTone } {
  if (last.status === 'queued') return { label: '排队', tone: 'info' }
  if (last.status === 'running') return { label: '处理中', tone: 'primary' }
  if (last.status === 'failed' || !last.ok) return { label: '失败', tone: 'danger' }
  return { label: '成功', tone: 'success' }
}

function parserNext(schedule: ParserSchedule | undefined): string {
  if (!schedule) return '—'
  if (schedule.run_mode === 'now') return '保存后'
  if (schedule.run_mode === 'once' && !schedule.next_run_at) {
    return schedule.run_at ? '已执行' : '不自动'
  }
  if (!schedule.run_at) return '不自动'
  return formatStamp(schedule.next_run_at)
}

function parserRunCells(schedule: ParserSchedule | undefined) {
  const last = schedule?.last ?? null
  const next = parserNext(schedule)
  const duration = !last
    ? '—'
    : isParserOpen(last)
      ? '进行中'
      : last.duration_ms == null
        ? '—'
        : formatElapsed(last.duration_ms)
  const outcome = last ? parserOutcome(last) : null
  return [
    next,
    outcome ? (
      <span key="last" title={last?.error || undefined}>
        <Tag tone={outcome.tone}>{outcome.label}</Tag>
      </span>
    ) : (
      '—'
    ),
    duration,
  ]
}

/* ---------- 通用表单 Modal ---------- */

function ConfigSectionModal({
  kind,
  multi,
  editing,
  forceDefault = false,
  locked,
  token,
  kindOptions,
  showDefault: showDefaultProp,
  onClose,
  onSubmit,
}: {
  kind: ConfigKind
  multi: boolean
  editing: ConfigProfile | null
  forceDefault?: boolean
  locked: boolean
  token: string
  kindOptions?: ConfigKind[]
  showDefault?: boolean
  onClose: () => void
  onSubmit: (kind: ConfigKind, draft: Draft, asDefault: boolean) => Promise<boolean>
}) {
  const isNew = !editing
  const options = isNew ? (kindOptions ?? []) : []
  const [kindKey, setKindKey] = useState(kind.kind)
  const activeKind = options.find((item) => item.kind === kindKey) ?? kind
  const activeMulti = activeKind.kind === kind.kind ? multi : activeKind.multiple
  const maskedUrl = editing?.masked?.url ?? ''
  const [draft, setDraft] = useState<Draft>(() => {
    const base = editing ? profileToDraft(editing, kind) : blank(kind, multi)
    // 地址是密钥, 后端只给脱敏预览; 直接摆进输入框, 原样提交时按「不修改」处理
    if (maskedUrl) base.url = maskedUrl
    return base
  })
  // 已在服役的那条默认配置, 开关直接是打开状态
  const [asDefault, setAsDefault] = useState(editing ? editing.selected : forceDefault)
  const [submitting, setSubmitting] = useState(false)
  const { states, run: runTest } = useConnectionTest(token)

  // 没动过脱敏地址就当没填, 后端会沿用库里的原值
  function payloadDraft(): Draft {
    return maskedUrl && draft.url === maskedUrl ? { ...draft, url: '' } : draft
  }

  function testPayload() {
    const built = buildPayload(activeKind, payloadDraft(), {
      mode: 'test',
      editing: !!editing,
      skipSecret: (field) => field.name === 'url' && !needsUrl(draft),
    })
    return {
      kind: activeKind.kind,
      ...(editing ? { name: editing.name } : {}),
      public: built.ok ? built.payload.public : {},
      secret: built.ok ? built.payload.secret : {},
    }
  }

  function patch(field: string, value: string) {
    setDraft((current) => ({ ...current, [field]: value }))
  }

  function changeKind(nextKey: string) {
    const next = options.find((item) => item.kind === nextKey)
    if (!next) return
    setKindKey(nextKey)
    setDraft(blank(next, next.multiple))
  }

  const shortPublic = activeKind.public_fields.filter(
    (field) => field.input !== 'bool' && !isWideField(field.name, field.label),
  )
  const shortSecret = activeKind.secret_fields.filter(
    (field) => !isWideField(field.name, field.label),
  )
  const widePublic = activeKind.public_fields.filter(
    (field) => field.input !== 'bool' && isWideField(field.name, field.label),
  )
  const wideSecret = activeKind.secret_fields.filter(
    (field) => isWideField(field.name, field.label),
  )
  const switches = activeKind.public_fields.filter((field) => field.input === 'bool')
  const showDefault = showDefaultProp ?? activeMulti

  async function submit() {
    setSubmitting(true)
    const ok = await onSubmit(activeKind, payloadDraft(), asDefault)
    setSubmitting(false)
    if (ok) onClose()
  }

  return (
    <ConfigFormModal
      title={isNew ? `新增 ${activeKind.label}` : `编辑 ${editing?.name ?? kind.label}`}
      locked={locked}
      submitting={submitting}
      onClose={onClose}
      onSubmit={submit}
      onTest={() => void runTest('modal', testPayload())}
      testState={states.modal}
    >
      {options.length > 1 ? (
        <FormField label="类型">
          <Select
            value={activeKind.kind}
            ariaLabel="类型"
            disabled={locked}
            onChange={changeKind}
            options={options.map((item) => ({ value: item.kind, label: item.label }))}
          />
        </FormField>
      ) : null}

      {activeMulti ? (
        <FormField label="名字">
          <input
            value={draft.name}
            disabled={locked || !isNew}
            onChange={(event) => patch('name', event.target.value)}
            placeholder={`例如 ${activeKind.kind}-01`}
          />
        </FormField>
      ) : null}

      {/* 普通输入框（短字段） */}
      {shortPublic.map((field) =>
        field.name === 'run_at' && draft.run_mode === 'now' ? null : field.choices?.length ? (
          <FormField
            key={field.name}
            label={field.label}
            hint={
              field.name === 'run_mode'
                ? '立即执行在保存后扫描。定时执行每天重复。执行一次只跑一遍。'
                : undefined
            }
          >
            <Select
              value={draft[field.name] ?? field.choices[0]}
              ariaLabel={field.label}
              disabled={locked}
              onChange={(next) => {
                patch(field.name, next)
                if (field.name === 'run_mode' && next === 'now') patch('run_at', '')
              }}
              options={field.choices.map((choice) => ({
                value: choice,
                label: field.choice_labels?.[choice] ?? choice,
                disabled: field.choice_disabled?.includes(choice),
              }))}
            />
          </FormField>
        ) : (
          <FormField
            key={field.name}
            label={`${field.label}${field.optional ? '（可留空）' : ''}`}
            hint={
              field.name === 'run_at'
                ? draft.run_mode === 'once'
                  ? '到这个时刻执行一次，跑完不再重复。'
                  : '每天这个时刻自动扫描。'
                : field.name === 'suffixes'
                  ? '留空按 md。多个用逗号分开，例如 md,txt。文件按文本读取。'
                  : undefined
            }
          >
            <input
              type={field.input === 'time' ? 'time' : 'text'}
              step={field.input === 'time' ? 60 : undefined}
              value={draft[field.name] ?? ''}
              placeholder={field.name === 'suffixes' ? 'md, txt' : undefined}
              disabled={locked}
              inputMode={
                field.input === 'float'
                  ? 'decimal'
                  : field.input === 'int'
                    ? 'numeric'
                    : undefined
              }
              onChange={(event) => patch(field.name, event.target.value)}
            />
          </FormField>
        ),
      )}

      {/* 短密钥紧跟短字段, 保证两列不留空格 */}
      {shortSecret.map((field) => (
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

      {/* 地址/路径这类长字段独占整行 */}
      {widePublic.map((field) => (
        <FormField
          key={field.name}
          label={`${field.label}${field.optional ? '（可留空）' : ''}`}
          wide
        >
          <input
            value={draft[field.name] ?? ''}
            disabled={locked}
            inputMode={
                field.input === 'float'
                  ? 'decimal'
                  : field.input === 'int'
                    ? 'numeric'
                    : undefined
              }
            onChange={(event) => patch(field.name, event.target.value)}
          />
        </FormField>
      ))}

      {wideSecret.map((field) =>
        field.name === 'url' && !needsUrl(draft) ? null : (
          <FormField
            key={field.name}
            label={field.label}
            wide
            hint={
              field.name !== 'url' || !maskedUrl
                ? undefined
                : '密码已脱敏：保留 *** 就沿用原密码，只改主机或端口也行；想换密码就把整条地址重填'
            }
          >
            <input
              type={field.name === 'url' ? 'text' : 'password'}
              autoComplete="new-password"
              value={draft[field.name] ?? ''}
              disabled={locked}
              onChange={(event) => patch(field.name, event.target.value)}
              placeholder={
                field.name !== 'url'
                  ? undefined
                  : activeKind.kind === 'nats'
                    ? 'nats://'
                    : 'redis:// 或 rediss://'
              }
            />
          </FormField>
        ),
      )}

      {/* 开关类字段统一排在所有输入框后面 */}
      {switches.map((field) => (
        <SwitchField
          key={field.name}
          label={field.label}
          checked={draft[field.name] === 'true'}
          disabled={locked}
          onChange={(checked) => patch(field.name, checked ? 'true' : 'false')}
        />
      ))}

      {showDefault ? (
        <SwitchField
          label="默认"
          checked={asDefault}
          disabled={locked}
          onChange={setAsDefault}
        />
      ) : null}
    </ConfigFormModal>
  )
}

/* ---------- 保存 ---------- */

function persistKind({
  kind,
  draft,
  name,
  editing,
  asDefault,
  forceDefault,
  onError,
  run,
  token,
}: {
  kind: ConfigKind
  draft: Draft
  name: string
  editing: ConfigProfile | null
  asDefault: boolean
  forceDefault: boolean
  onError: (text: string) => void
  run: (action: () => Promise<ConfigView>, text: string) => Promise<boolean>
  token: string
}): Promise<boolean> {
  const nameError = validateName(name)
  if (nameError) {
    onError(nameError)
    return Promise.resolve(false)
  }

  const built = buildPayload(kind, draft, {
    editing: !!editing,
    skipSecret: (field) => field.name === 'url' && !needsUrl(draft),
  })
  if (!built.ok) {
    onError(built.error)
    return Promise.resolve(false)
  }

  const makeDefault = asDefault || forceDefault
  const notice =
    kind.kind === 'parser'
      ? parserSaveMessage(built.payload.public.run_mode, built.payload.public.run_at)
      : makeDefault
        ? LIVE_KINDS.has(kind.kind)
          ? liveSaveMessage(kind.kind)
          : '已保存并设为默认。重启服务后才会使用。密钥不会再显示出来。'
        : '已保存。密钥不会再显示出来。'
  return run(
    () =>
      saveConfig(
        {
          kind: kind.kind,
          name,
          public: built.payload.public,
          secret: built.payload.secret,
          select: makeDefault,
        },
        token,
      ),
    notice,
  )
}

/* ---------- 每个 kind 的 Section ---------- */

function KindSection({
  kind,
  multi,
  locked,
  token,
  onError,
  run,
  shareDefault = false,
  siblingSelected = false,
  showFields = [],
  hideDefault = false,
  trackRuns = false,
}: {
  kind: ConfigKind
  multi: boolean
  locked: boolean
  token: string
  onError: (text: string) => void
  run: (action: () => Promise<ConfigView>, text: string) => Promise<boolean>
  shareDefault?: boolean
  siblingSelected?: boolean
  /** 选填字段默认不进表格，这里点名的字段照常成列。 */
  showFields?: string[]
  hideDefault?: boolean
  trackRuns?: boolean
}) {
  const [modalOpen, setModalOpen] = useState(false)
  const [editing, setEditing] = useState<ConfigProfile | null>(null)
  const [deleting, setDeleting] = useState<ConfigProfile | null>(null)
  const [search, setSearch] = useState('')
  const [schedules, setSchedules] = useState<ParserSchedule[]>([])
  const [scheduleError, setScheduleError] = useState<string | null>(null)
  const [scheduleTick, setScheduleTick] = useState(0)
  const [runningName, setRunningName] = useState<string | null>(null)
  const [runNote, setRunNote] = useState<string | null>(null)
  const { states, run: runTest } = useConnectionTest(token)
  const showDefault = !hideDefault && (multi || shareDefault)
  const profileKey = kind.profiles
    .map(
      (profile) =>
        `${profile.name}:${String(profile.public.run_mode ?? '')}:${String(profile.public.run_at ?? '')}`,
    )
    .join('|')
  const scheduleByName = useMemo(
    () => new Map(schedules.map((item) => [item.name, item])),
    [schedules],
  )

  useEffect(() => {
    if (!trackRuns) return
    let stop = false
    let timer = 0
    async function tick() {
      try {
        const view = await loadParserSchedules(token)
        if (stop) return
        setSchedules(view.profiles)
        setScheduleError(null)
        const open = view.profiles.some((item) => isParserOpen(item.last))
        timer = window.setTimeout(tick, open ? 3000 : 15000)
      } catch (reason: unknown) {
        if (stop || isAbort(reason)) return
        setScheduleError(errorText(reason))
        timer = window.setTimeout(tick, 15000)
      }
    }
    void tick()
    return () => {
      stop = true
      window.clearTimeout(timer)
    }
  }, [trackRuns, token, profileKey, scheduleTick])

  async function runNow(name: string) {
    setRunningName(name)
    setRunNote(null)
    try {
      await runParser(name, token)
      setRunNote('已开始解析。改过的文件会重新切块，没改过的跳过。')
      setScheduleTick((value) => value + 1)
    } catch (reason: unknown) {
      if (!isAbort(reason)) onError(errorText(reason))
    } finally {
      setRunningName(null)
    }
  }
  // 表格列来自实际字段定义, 不再笼统叫「配置」
  const columns = useMemo(
    () =>
      kind.public_fields.filter(
        (field) =>
          field.input !== 'bool' && (!field.optional || showFields.includes(field.name)),
      ),
    [kind.public_fields, showFields],
  )
  const filteredProfiles = useMemo(() => {
    const q = search.trim().toLowerCase()
    if (!q) return kind.profiles
    return kind.profiles.filter((profile) => {
      const text = [
        profile.name,
        ...kind.public_fields.map((field) => fieldText(field, profile.public[field.name])),
      ]
        .join(' ')
        .toLowerCase()
      return text.includes(q)
    })
  }, [kind.profiles, kind.public_fields, search])

  const forceDefault = showDefault
    ? kind.profiles.length === 0 && !siblingSelected
    : !multi || kind.profiles.length === 0
  const modalDefault = kind.profiles.length === 0 && !siblingSelected

  async function save(draft: Draft, asDefault: boolean) {
    const name = (multi ? draft.name : kind.profiles[0]?.name || 'default').trim()
    return persistKind({
      kind,
      draft,
      name,
      editing,
      asDefault,
      forceDefault,
      onError,
      run,
      token,
    })
  }

  const tableColumns: ConfigColumn[] = [
    { key: 'name', label: '名字' },
    ...columns.map((field) => ({ key: field.name, label: field.label })),
    ...(showDefault ? [{ key: 'default', label: '默认' }] : []),
    ...(trackRuns
      ? [
          { key: 'next', label: '下次执行' },
          { key: 'last', label: '上次结果' },
          { key: 'duration', label: '耗时' },
        ]
      : []),
    { key: 'actions', label: '操作', align: 'right' as const },
  ]

  return (
    <section className="config-block">
      {scheduleError ? <Banner tone="bad" text={scheduleError} /> : null}
      {runNote ? <p className="muted-hint">{runNote}</p> : null}
      <ConfigToolbar
        search={search}
        onSearch={setSearch}
        placeholder="搜索名字或配置…"
        onAdd={
          multi || kind.profiles.length === 0
            ? () => {
                setEditing(null)
                setModalOpen(true)
              }
            : undefined
        }
        addDisabled={locked}
      />

      <ConfigTable
        columns={tableColumns}
        rows={filteredProfiles.map((profile) => ({
          key: profile.name,
          selected: showDefault ? profile.selected : false,
          cells: [
            <span className="mono">{profile.name}</span>,
            ...columns.map((field) => {
              const text = fieldText(field, profile.public[field.name])
              return isWideField(field.name, field.label) ? (
                <span key={field.name} className="mono url-cell" title={text}>
                  {text}
                </span>
              ) : (
                <span title={text || undefined}>{text}</span>
              )
            }),
            ...(showDefault
              ? [
                  <DefaultCell
                    selected={profile.selected}
                    locked={locked}
                    onSetDefault={
                      profile.selected
                        ? undefined
                        : () =>
                            void run(
                              () => selectConfig(kind.kind, profile.name, token),
                              '已设为默认。重启服务后才会改用这一条。',
                            )
                    }
                  />,
                ]
              : []),
            ...(trackRuns ? parserRunCells(scheduleByName.get(profile.name)) : []),
          ],
          actions: (
            <ConfigRowActions
              locked={locked || runningName === profile.name}
              testState={states[`${kind.kind}:${profile.name}`]}
              onRun={
                trackRuns
                  ? () => {
                      void runNow(profile.name)
                    }
                  : undefined
              }
              runLabel={
                isParserOpen(scheduleByName.get(profile.name)?.last) ? '解析中' : '立即解析'
              }
              runDisabled={isParserOpen(scheduleByName.get(profile.name)?.last)}
              onTest={() =>
                void runTest(`${kind.kind}:${profile.name}`, {
                  kind: kind.kind,
                  name: profile.name,
                })
              }
              onEdit={() => {
                setEditing(profile)
                setModalOpen(true)
              }}
              onDelete={
                profile.selected && showDefault ? undefined : () => setDeleting(profile)
              }
            />
          ),
        }))}
        emptyText={`还没有任何 ${kind.label}，点右上角「新增」开始吧。`}
        filtered={kind.profiles.length > 0 && search.trim() !== ''}
        resetKey={search}
      />

      {modalOpen ? (
        <ConfigSectionModal
          kind={kind}
          multi={multi}
          editing={editing}
          forceDefault={modalDefault}
          showDefault={showDefault}
          locked={locked}
          token={token}
          onClose={() => {
            setModalOpen(false)
            setEditing(null)
          }}
          onSubmit={async (_kind, draft, asDefault) => save(draft, asDefault)}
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
              () => deleteConfig(kind.kind, deleting.name, token),
              trackRuns ? '已删除。这条定时扫描已取消。' : '已删除。重启服务后生效。',
            )
            if (ok) setDeleting(null)
          }}
          onCancel={() => setDeleting(null)}
        />
      ) : null}
    </section>
  )
}

/* ---------- 多 kind 合并列表（缓存 / 队列） ---------- */

type MergedRow = { kind: ConfigKind; profile: ConfigProfile }

// 类型以后端字段为准 (sqlite 里存的 backend), 旧版单独 kind 才退回标签
function typeLabel(kind: ConfigKind, profile: ConfigProfile): string {
  const backend = profile.public.backend
  if (typeof backend === 'string' && backend) {
    const field = kind.public_fields.find((item) => item.name === 'backend')
    return field?.choice_labels?.[backend] ?? backend
  }
  return kind.label
}

function addressOf(profile: ConfigProfile): string {
  const pub = profile.public
  for (const key of ['endpoint', 'uri', 'url']) {
    const value = pub[key]
    if (typeof value === 'string' && value) return value
  }
  if (typeof pub.host === 'string' && pub.host) {
    return pub.port ? `${pub.host}:${String(pub.port)}` : pub.host
  }
  // 地址存成密钥时，后端只给脱敏预览
  return profile.masked?.url || '—'
}

function MergedSection({
  kinds,
  title,
  allowMultiple,
  locked,
  token,
  onError,
  run,
}: {
  kinds: ConfigKind[]
  title: string
  allowMultiple: boolean
  locked: boolean
  token: string
  onError: (text: string) => void
  run: (action: () => Promise<ConfigView>, text: string) => Promise<boolean>
}) {
  const [search, setSearch] = useState('')
  const [modalOpen, setModalOpen] = useState(false)
  const [editing, setEditing] = useState<MergedRow | null>(null)
  const [deleting, setDeleting] = useState<MergedRow | null>(null)
  const { states, run: runTest } = useConnectionTest(token)

  const rows = useMemo<MergedRow[]>(
    () => kinds.flatMap((kind) => kind.profiles.map((profile) => ({ kind, profile }))),
    [kinds],
  )
  const anySelected = rows.some((row) => row.profile.selected)
  // 新增只针对支持多条的 kind; 旧版单条 kind 只展示已有记录
  const multiKinds = kinds.filter((kind) => kind.multiple)
  const addable =
    multiKinds.length > 0 ? multiKinds : kinds.filter((kind) => kind.profiles.length === 0)
  const hasAddress = rows.some((row) => addressOf(row.profile) !== '—')
  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase()
    if (!q) return rows
    return rows.filter(({ kind, profile }) => {
      const text = [typeLabel(kind, profile), profile.name, addressOf(profile)]
        .join(' ')
        .toLowerCase()
      return text.includes(q)
    })
  }, [rows, search])

  async function save(kind: ConfigKind, draft: Draft, asDefault: boolean) {
    const multi = kind.multiple || allowMultiple
    const name = (multi ? draft.name : kind.profiles[0]?.name || 'default').trim()
    return persistKind({
      kind,
      draft,
      name,
      editing: editing?.profile ?? null,
      asDefault,
      forceDefault: kind.profiles.length === 0 && !anySelected,
      onError,
      run,
      token,
    })
  }

  const initialKind = editing?.kind ?? addable[0]
  const tableColumns: ConfigColumn[] = [
    { key: 'type', label: '类型' },
    { key: 'name', label: '名字' },
    ...(hasAddress ? [{ key: 'address', label: '地址' }] : []),
    { key: 'default', label: '默认' },
    { key: 'actions', label: '操作', align: 'right' },
  ]

  return (
    <section className="config-block">
      <ConfigToolbar
        search={search}
        onSearch={setSearch}
        placeholder="搜索名字或地址…"
        onAdd={
          addable.length > 0
            ? () => {
                setEditing(null)
                setModalOpen(true)
              }
            : undefined
        }
        addDisabled={locked}
      />

      <ConfigTable
        columns={tableColumns}
        rows={filtered.map(({ kind, profile }) => ({
          key: `${kind.kind}:${profile.name}`,
          selected: profile.selected,
          cells: [
            <TypeBadge>{typeLabel(kind, profile)}</TypeBadge>,
            <span className="mono">{profile.name}</span>,
            ...(hasAddress ? [addressOf(profile)] : []),
            <DefaultCell
              selected={profile.selected}
              locked={locked}
              onSetDefault={
                profile.selected
                  ? undefined
                  : () =>
                      void run(
                        () => selectConfig(kind.kind, profile.name, token),
                        liveSelectMessage(kind.kind),
                      )
              }
            />,
          ],
          actions: (
            <ConfigRowActions
              locked={locked}
              testState={states[`${kind.kind}:${profile.name}`]}
              onTest={() =>
                void runTest(`${kind.kind}:${profile.name}`, {
                  kind: kind.kind,
                  name: profile.name,
                })
              }
              onEdit={() => {
                setEditing({ kind, profile })
                setModalOpen(true)
              }}
              onDelete={
                profile.selected
                  ? undefined
                  : () => setDeleting({ kind, profile })
              }
            />
          ),
        }))}
        emptyText={`还没有任何${title}配置，点右上角「新增」开始吧。`}
        filtered={rows.length > 0 && search.trim() !== ''}
        resetKey={search}
      />

      {modalOpen && initialKind ? (
        <ConfigSectionModal
          kind={initialKind}
          multi={initialKind.multiple || allowMultiple}
          editing={editing?.profile ?? null}
          forceDefault={!anySelected}
          locked={locked}
          token={token}
          kindOptions={editing ? undefined : addable}
          showDefault
          onClose={() => {
            setModalOpen(false)
            setEditing(null)
          }}
          onSubmit={save}
        />
      ) : null}

      {deleting ? (
        <ConfirmDialog
          title={`删除「${deleting.profile.name}」？`}
          body="配置会标记为删除并从列表移除，界面不能恢复。"
          confirmLabel="删除"
          danger
          busy={locked}
          onConfirm={async () => {
            const ok = await run(
              () => deleteConfig(deleting.kind.kind, deleting.profile.name, token),
              '已删除。',
            )
            if (ok) setDeleting(null)
          }}
          onCancel={() => setDeleting(null)}
        />
      ) : null}
    </section>
  )
}

/* ---------- 主页面 ---------- */

export function KindConfigPage({
  kindId,
  title,
  lede,
  extraKindIds = [],
  allowMultiple = false,
  merged = false,
  showFields = [],
  hideDefault = false,
  trackRuns = false,
}: {
  kindId: string
  title: string
  lede?: string
  extraKindIds?: string[]
  allowMultiple?: boolean
  merged?: boolean
  /** 选填字段默认不进表格，这里点名的字段照常成列。 */
  showFields?: string[]
  hideDefault?: boolean
  trackRuns?: boolean
}) {
  const { token, view, error, setError, notice, setNotice, busy, run } = useConfig()
  const kind = view?.kinds.find((item) => item.kind === kindId)
  const extras = extraKindIds
    .map((id) => view?.kinds.find((item) => item.kind === id))
    .filter((item): item is ConfigKind => item !== undefined)
  const locked = !view?.key_ready || busy
  const group = [kindId, ...extraKindIds]
  const shareDefault = extraKindIds.length > 0

  function siblingSelected(id: string): boolean {
    return group.some(
      (item) =>
        item !== id &&
        view?.kinds.find((entry) => entry.kind === item)?.profiles.some((profile) => profile.selected),
    )
  }

  return (
    <div className="page">
      {lede ? <p className="lede">{lede}</p> : null}
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      {view && !view.key_ready ? (
        <Banner
          tone="bad"
          text="还没有解密密钥。部署时先运行 python -m app.migrate_secrets，它会生成 data/secrets.key 并把 .env 里的密钥迁入数据库。"
        />
      ) : null}
      {!view && !error ? <p className="empty">正在读取…</p> : null}
      {kind && merged ? (
        <MergedSection
          kinds={[kind, ...extras]}
          title={title}
          allowMultiple={allowMultiple}
          locked={locked}
          token={token}
          onError={setError}
          run={run}
        />
      ) : null}
      {!merged && kind ? (
        <KindSection
          kind={kind}
          multi={kind.multiple || allowMultiple}
          locked={locked}
          token={token}
          onError={setError}
          run={run}
          shareDefault={shareDefault}
          siblingSelected={siblingSelected(kind.kind)}
          showFields={showFields}
          hideDefault={hideDefault}
          trackRuns={trackRuns}
        />
      ) : null}
      {!merged
        ? extras.map((item) => (
            <KindSection
              key={item.kind}
              kind={item}
              multi={item.multiple || allowMultiple}
              locked={locked}
              token={token}
              onError={setError}
              run={run}
              shareDefault={shareDefault}
              siblingSelected={siblingSelected(item.kind)}
            />
          ))
        : null}
    </div>
  )
}
