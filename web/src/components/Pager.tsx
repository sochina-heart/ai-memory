import { useEffect, useState } from 'react'
import { PAGE_SIZES, PAGE_SIZE_DEFAULT } from '../constants.ts'
import { Select } from './ui/Select.tsx'

function sizeOf(value: number): number {
  return PAGE_SIZES.some((item) => item === value) ? value : PAGE_SIZE_DEFAULT
}

/** 每页条数选择：Pager 与无分页的检索页共用，改一处即可统一整改。 */
export function PageSizeSelect({
  value,
  onChange,
  disabled,
  label = '每页',
}: {
  value: number
  onChange: (size: number) => void
  disabled?: boolean
  label?: string
}) {
  return (
    <label className="page-size">
      {label}
      <Select
        className="select--sm"
        value={String(sizeOf(value))}
        ariaLabel={label}
        disabled={disabled}
        options={PAGE_SIZES.map((size) => ({ value: String(size), label: String(size) }))}
        onChange={(next) => onChange(sizeOf(Number(next)))}
      />
    </label>
  )
}

/** 前端本地分页：统一页码、每页条数、越界回收与筛选重置。 */
export function useLocalPagination({
  total,
  pageSize: initialPageSize = PAGE_SIZE_DEFAULT,
  resetKey = '',
}: {
  total: number
  pageSize?: number
  /** 搜索/筛选变化时传入新的 key，自动回到第一页。 */
  resetKey?: string
}) {
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(initialPageSize)

  useEffect(() => {
    setPage(1)
  }, [resetKey])

  const pages = Math.max(1, Math.ceil(total / pageSize))
  const safePage = Math.min(page, pages)

  useEffect(() => {
    setPage((current) => Math.min(current, pages))
  }, [pages])

  function changePageSize(size: number) {
    setPageSize(size)
    setPage(1)
  }

  /** 直接展开到 <Pager {...pager} />，页面不再重复拼装分页参数。 */
  const pager = {
    page: safePage,
    pages,
    total,
    pageSize,
    hasPrev: safePage > 1,
    hasNext: safePage < pages,
    loading: false,
    onPrev: () => setPage(Math.max(1, safePage - 1)),
    onNext: () => setPage(Math.min(pages, safePage + 1)),
    onPage: setPage,
    onPageSize: changePageSize,
  }

  return {
    page: safePage,
    pageSize,
    start: (safePage - 1) * pageSize,
    setPage,
    setPageSize: changePageSize,
    pager,
  }
}

/** 全站统一分页条：页码、总数、首页/末页和每页条数都在这里维护。 */
export function Pager({
  page,
  pages,
  total,
  pageSize,
  hasPrev,
  hasNext,
  loading,
  onPrev,
  onNext,
  onPage,
  onPageSize,
}: {
  page: number
  pages: number
  total: number
  pageSize: number
  hasPrev: boolean
  hasNext: boolean
  loading: boolean
  onPrev: () => void
  onNext: () => void
  onPage?: (page: number) => void
  onPageSize?: (size: number) => void
}) {
  if (total <= 0) return null
  const paged = pages > 1

  return (
    <nav className="pager" aria-label="分页">
      {paged && onPage ? (
        <button type="button" disabled={!hasPrev || loading} onClick={() => onPage(1)}>
          首页
        </button>
      ) : null}
      {paged ? (
        <button type="button" disabled={!hasPrev || loading} onClick={onPrev}>
          上一页
        </button>
      ) : null}
      <span className="pager-info">
        {paged ? (
          <>
            第 <b>{page}</b> / {pages} 页 ·{' '}
          </>
        ) : null}
        共 {total} 条
      </span>
      {paged ? (
        <button type="button" disabled={!hasNext || loading} onClick={onNext}>
          下一页
        </button>
      ) : null}
      {paged && onPage ? (
        <button type="button" disabled={!hasNext || loading} onClick={() => onPage(pages)}>
          末页
        </button>
      ) : null}
      {onPageSize ? <PageSizeSelect value={pageSize} onChange={onPageSize} disabled={loading} /> : null}
    </nav>
  )
}
