import type { ConfigField, ConfigKind, ConfigProfile } from '../../api.ts'

export const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/

export type Draft = Record<string, string>

export type ConfigPayload = {
  public: Record<string, string | number | boolean>
  secret: Record<string, string>
}

/** 地址/路径这类长字段在表单里独占整行。 */
export function isWideField(name: string, label: string): boolean {
  return /(url|uri|path|endpoint|路径|地址)/i.test(`${name} ${label}`)
}

export function validateName(name: string): string | null {
  if (NAME_RE.test(name)) return null
  return '名字要以字母或数字开头，只能包含字母、数字、点、下划线和连字符'
}

/** 把后端配置回填成表单草稿；密钥不回显。 */
export function profileToDraft(profile: ConfigProfile, kind: ConfigKind): Draft {
  const draft: Draft = { name: profile.name }
  for (const field of kind.public_fields) {
    const raw = profile.public[field.name]
    if (field.input === 'bool') {
      draft[field.name] = typeof raw === 'boolean' ? (raw ? 'true' : 'false') : ''
    } else {
      draft[field.name] = String(raw ?? field.choices?.[0] ?? '')
    }
  }
  for (const field of kind.secret_fields) draft[field.name] = ''
  return draft
}

type BuildOptions = {
  /** test 模式只收集已填写的值，不校验必填项。 */
  mode?: 'save' | 'test'
  /** 编辑时密钥留空表示不变，不报错。 */
  editing?: boolean
  /** 按 provider/backend 等条件过滤字段。 */
  applies?: (field: ConfigField) => boolean
  /** 额外跳过某些密钥字段（例如非 URL 后端不需要 url）。 */
  skipSecret?: (field: ConfigField) => boolean
}

/** 按字段定义把表单草稿转换成保存/测试用的 payload。 */
export function buildPayload(
  definition: Pick<ConfigKind, 'public_fields' | 'secret_fields'>,
  draft: Draft,
  { mode = 'save', editing = false, applies, skipSecret }: BuildOptions = {},
): { ok: true; payload: ConfigPayload } | { ok: false; error: string } {
  const publicFields: ConfigPayload['public'] = {}

  for (const field of definition.public_fields) {
    if (applies && !applies(field)) continue
    const raw = (draft[field.name] ?? '').trim()

    if (field.input === 'bool') {
      if (raw) publicFields[field.name] = raw === 'true'
      continue
    }

    if (!raw) {
      if (mode === 'test' || field.optional) continue
      return { ok: false, error: `${field.label}要填写` }
    }

    if (field.input === 'int' || field.input === 'float') {
      const value = Number(raw)
      const wantsInt = field.input === 'int'
      if (!Number.isFinite(value) || (wantsInt && !Number.isInteger(value))) {
        if (mode === 'test') continue
        return { ok: false, error: `${field.label}要是${wantsInt ? '整数' : '数字'}` }
      }
      // 声明了上下限就按它校验；没声明沿用端口那套 1 到 65535。
      const low = field.low ?? (wantsInt ? 1 : undefined)
      const high = field.high ?? (wantsInt ? 65535 : undefined)
      if ((low !== undefined && value < low) || (high !== undefined && value > high)) {
        if (mode === 'test') continue
        const range =
          low !== undefined && high !== undefined
            ? `${low} 到 ${high}`
            : low !== undefined
              ? `大于等于 ${low}`
              : `小于等于 ${high}`
        return { ok: false, error: `${field.label}要在 ${range} 之间` }
      }
      publicFields[field.name] = value
      continue
    }

    publicFields[field.name] = raw
  }

  const secret: ConfigPayload['secret'] = {}
  for (const field of definition.secret_fields) {
    if (applies && !applies(field)) continue
    if (skipSecret?.(field)) continue
    const value = draft[field.name] ?? ''
    if (!value) {
      if (mode === 'test' || editing || field.optional) continue
      return { ok: false, error: `${field.label}要填写。` }
    }
    secret[field.name] = value
  }

  return { ok: true, payload: { public: publicFields, secret } }
}

/** 表格里按字段定义展示值，空值统一显示破折号。 */
export function fieldText(value: unknown): string {
  if (value === undefined || value === null || value === '') return '—'
  if (typeof value === 'boolean') return value ? '是' : '否'
  return String(value)
}
