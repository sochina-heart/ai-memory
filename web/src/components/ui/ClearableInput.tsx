import type { InputHTMLAttributes } from 'react'
import { ClearButton } from './ClearButton.tsx'

/** 查询条件用的文本输入框：右侧带 X，长内容可一键清空。 */
export function ClearableInput({
  value,
  onChange,
  onClear,
  className = '',
  clearLabel = '清除输入',
  ...rest
}: Omit<InputHTMLAttributes<HTMLInputElement>, 'value' | 'onChange' | 'className' | 'type'> & {
  value: string
  onChange: (value: string) => void
  onClear?: () => void
  className?: string
  clearLabel?: string
}) {
  return (
    <span className={['clearable-input', className].filter(Boolean).join(' ')}>
      <input
        {...rest}
        type="text"
        value={value}
        onChange={(event) => onChange(event.target.value)}
      />
      {value ? (
        <ClearButton
          className="clearable-input-clear"
          label={clearLabel}
          onClear={() => (onClear ? onClear() : onChange(''))}
        />
      ) : null}
    </span>
  )
}
