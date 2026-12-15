import type { ButtonHTMLAttributes, ReactNode, Ref } from 'react'

export type ButtonVariant = 'primary' | 'default' | 'danger' | 'success' | 'warning'
export type ButtonSize = 'md' | 'sm'

const VARIANT_CLASS: Record<ButtonVariant, string> = {
  primary: 'btn--primary',
  default: 'btn--default',
  danger: 'btn--danger',
  success: 'btn--success',
  warning: 'btn--warning',
}

/** 全站统一按钮：Element 风格的尺寸/描边，配色沿用项目主题。 */
export function Button({
  variant = 'default',
  size = 'md',
  className,
  icon,
  ref,
  type = 'button',
  children,
  ...rest
}: ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: ButtonVariant
  size?: ButtonSize
  icon?: ReactNode
  ref?: Ref<HTMLButtonElement>
}) {
  return (
    <button
      {...rest}
      ref={ref}
      type={type}
      className={[
        'btn',
        VARIANT_CLASS[variant],
        size === 'sm' ? 'btn--sm' : '',
        className ?? '',
      ]
        .filter(Boolean)
        .join(' ')}
    >
      {icon}
      {children}
    </button>
  )
}
