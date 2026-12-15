import type { ReactNode } from 'react'

export type TabItem = {
  value: string
  label: ReactNode
}

/** 同一件事的不同视图用下划线标签切换，不合并不必要的侧栏入口。 */
export function Tabs({
  items,
  value,
  onChange,
  ariaLabel,
}: {
  items: readonly TabItem[]
  value: string
  onChange: (value: string) => void
  ariaLabel?: string
}) {
  return (
    <div className="tabs" role="group" aria-label={ariaLabel}>
      {items.map((item) => (
        <button
          key={item.value}
          type="button"
          aria-pressed={item.value === value}
          onClick={() => onChange(item.value)}
        >
          {item.label}
        </button>
      ))}
    </div>
  )
}
