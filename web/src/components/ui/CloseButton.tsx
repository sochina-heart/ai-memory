import type { ButtonHTMLAttributes, Ref } from 'react'

/** 弹窗/抽屉右上角的统一关闭按钮。 */
export function CloseButton({
  ref,
  className = '',
  label = '关闭',
  ...rest
}: ButtonHTMLAttributes<HTMLButtonElement> & {
  ref?: Ref<HTMLButtonElement>
  label?: string
}) {
  return (
    <button
      {...rest}
      ref={ref}
      type="button"
      className={['icon-btn', className].filter(Boolean).join(' ')}
      aria-label={label}
    >
      <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
        <path
          d="M3.5 3.5 12.5 12.5M12.5 3.5 3.5 12.5"
          stroke="currentColor"
          strokeWidth="1.5"
          strokeLinecap="round"
        />
      </svg>
    </button>
  )
}
