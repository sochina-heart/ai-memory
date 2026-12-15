import type { ReactNode } from 'react'
import { Button } from '../ui/Button.tsx'
import { SearchInput } from '../ui/SearchInput.tsx'

export function SearchIcon() {
  return (
    <svg
      className="search-icon"
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <circle cx="11" cy="11" r="8" />
      <path d="m21 21-4.35-4.35" />
    </svg>
  )
}

function PlusIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" aria-hidden="true">
      <path d="M12 5v14M5 12h14" strokeLinecap="round" />
    </svg>
  )
}

/** 配置页统一工具栏：左搜索（可带筛选），右新增。 */
export function ConfigToolbar({
  search,
  onSearch,
  placeholder = '搜索…',
  filters,
  onAdd,
  addDisabled = false,
  addLabel = '新增',
}: {
  search: string
  onSearch: (value: string) => void
  placeholder?: string
  filters?: ReactNode
  onAdd?: () => void
  addDisabled?: boolean
  addLabel?: string
}) {
  return (
    <div className="toolbar-new">
      <div className="toolbar-new-left">
        <SearchInput
          value={search}
          onChange={onSearch}
          placeholder={placeholder}
          ariaLabel={placeholder}
        />
        {filters}
      </div>
      {onAdd ? (
        <Button
          variant="primary"
          className="btn-add"
          disabled={addDisabled}
          onClick={onAdd}
          icon={<PlusIcon />}
        >
          {addLabel}
        </Button>
      ) : null}
    </div>
  )
}
