import type { ReactNode } from 'react'

export type TagTone = 'info' | 'primary' | 'success' | 'warning' | 'danger'

/** Element 风格标签：22px 高、4px 圆角、浅色底 + 细边框。 */
export function Tag({
  tone = 'info',
  className = '',
  children,
}: {
  tone?: TagTone
  className?: string
  children: ReactNode
}) {
  return (
    <span
      className={['tag', tone === 'info' ? '' : `tag--${tone}`, className]
        .filter(Boolean)
        .join(' ')}
    >
      {children}
    </span>
  )
}
