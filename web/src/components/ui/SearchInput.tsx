import { ClearButton } from './ClearButton.tsx'
import { SearchIcon } from '../config/ConfigToolbar.tsx'

/** 全站统一搜索框：图标、清除按钮、回车提交都收在这里。 */
export function SearchInput({
  value,
  onChange,
  onEnter,
  onClear,
  placeholder = '搜索…',
  ariaLabel,
  maxLength,
  className = '',
}: {
  value: string
  onChange: (value: string) => void
  onEnter?: () => void
  onClear?: () => void
  placeholder?: string
  ariaLabel?: string
  maxLength?: number
  className?: string
}) {
  return (
    <div className={['search-input-wrap', className].filter(Boolean).join(' ')}>
      <SearchIcon />
      <input
        type="search"
        className="search-input"
        placeholder={placeholder}
        aria-label={ariaLabel}
        maxLength={maxLength}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => {
          if (event.key !== 'Enter' || !onEnter) return
          event.preventDefault()
          onEnter()
        }}
      />
      {value ? (
        <ClearButton
          className="search-clear"
          label="清除搜索"
          onClear={() => (onClear ? onClear() : onChange(''))}
        />
      ) : null}
    </div>
  )
}
