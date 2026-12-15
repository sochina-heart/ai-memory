import { SCOPE_ONLY, SCOPE_PRESETS } from '../constants.ts'
import { Select } from './ui/Select.tsx'

type Patch = Record<string, string | null>
type Only = (typeof SCOPE_ONLY)[number] | ''

function presetOf(includeGlobal: boolean, includeCold: boolean, includePrivate: boolean, only: Only): string {
  const found = SCOPE_PRESETS.find(
    (item) =>
      item.global === includeGlobal &&
      item.cold === includeCold &&
      item.private === includePrivate &&
      (item.only ?? '') === only,
  )
  return found?.value ?? 'custom'
}

/** 范围下拉：全部 / 仅当前项目 / 冷藏 / 私密 / 全部包含；简报视图只提供前两项。 */
export function ScopeSelect({
  includeGlobal,
  includeCold,
  includePrivate,
  only,
  onChange,
  className,
  brief = false,
}: {
  includeGlobal: boolean
  includeCold: boolean
  includePrivate: boolean
  only: Only
  onChange: (patch: Patch) => void
  className?: string
  brief?: boolean
}) {
  const options = brief
    ? SCOPE_PRESETS.filter((item) => item.value === 'all' || item.value === 'project')
    : SCOPE_PRESETS
  // 简报忽略冷藏/私密开关，当前值只看是否包含 global。
  const current = brief ? (includeGlobal ? 'all' : 'project') : presetOf(includeGlobal, includeCold, includePrivate, only)

  return (
    <label className={className}>
      范围
      <Select
        value={current}
        ariaLabel="范围"
        options={[
          ...(current === 'custom' ? [{ value: 'custom', label: '自定义' }] : []),
          ...options.map((item) => ({ value: item.value, label: item.label })),
        ]}
        onChange={(next) => {
          const preset = SCOPE_PRESETS.find((item) => item.value === next)
          if (!preset) return
          onChange({
            include_global: preset.global ? null : '0',
            include_cold: preset.cold ? '1' : null,
            include_private: preset.private ? '1' : null,
            only: preset.only ?? null,
            offset: null,
          })
        }}
      />
    </label>
  )
}
