/** 输入框右侧的 X 清除按钮，SearchInput 与 ClearableInput 共用。 */
export function ClearButton({
  onClear,
  label = '清除输入',
  className = '',
}: {
  onClear: () => void
  label?: string
  className?: string
}) {
  return (
    <button
      type="button"
      className={['clear-button', className].filter(Boolean).join(' ')}
      aria-label={label}
      onMouseDown={(event) => event.preventDefault()}
      onClick={onClear}
    >
      <svg width="12" height="12" viewBox="0 0 12 12" fill="none" aria-hidden="true">
        <path
          d="M2.5 2.5 9.5 9.5M9.5 2.5 2.5 9.5"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinecap="round"
        />
      </svg>
    </button>
  )
}
