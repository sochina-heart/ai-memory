import type { HTMLAttributes, ReactNode } from 'react'

/** 统一卡片：可选标题与右侧操作区，其余内容由调用方组合。 */
export function Card({
  title,
  actions,
  className = '',
  children,
  ...rest
}: HTMLAttributes<HTMLElement> & {
  title?: ReactNode
  actions?: ReactNode
}) {
  return (
    <article {...rest} className={['card', className].filter(Boolean).join(' ')}>
      {title || actions ? (
        <header className="card-head">
          {title ? <h2>{title}</h2> : null}
          {actions ? <div className="card-head-actions">{actions}</div> : null}
        </header>
      ) : null}
      {children}
    </article>
  )
}
