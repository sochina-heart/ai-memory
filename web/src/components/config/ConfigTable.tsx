import type { ReactNode } from 'react'
import { PAGE_SIZE_DEFAULT } from '../../constants.ts'
import { Pager, useLocalPagination } from '../Pager.tsx'
import { Button } from '../ui/Button.tsx'

export type ConfigColumn = {
  key: string
  label: ReactNode
  align?: 'left' | 'right'
  className?: string
}

export type ConfigRow = {
  key: string
  selected?: boolean
  cells: ReactNode[]
  actions?: ReactNode
}

/** 配置页统一表格：空态、默认行高亮、分页、右侧操作列。 */
export function ConfigTable({
  columns,
  rows,
  emptyText,
  noMatchText = '没有匹配的记录',
  filtered = false,
  pageSize = PAGE_SIZE_DEFAULT,
  resetKey = '',
  tableClassName = '',
}: {
  columns: ConfigColumn[]
  rows: ConfigRow[]
  emptyText: string
  noMatchText?: string
  /** 当前是否处于搜索/筛选状态，用于区分空态文案。 */
  filtered?: boolean
  /** 每页条数，默认与全局分页一致。 */
  pageSize?: number
  /** 搜索/筛选变化时传入新的 key，表格会自动回到第一页。 */
  resetKey?: string
  /** 页面级表格样式钩子，例如模型表需要单独分配列宽。 */
  tableClassName?: string
}) {
  const { start, pageSize: size, pager } = useLocalPagination({
    total: rows.length,
    pageSize,
    resetKey,
  })
  const visibleRows = rows.slice(start, start + size)

  if (rows.length === 0) {
    return <p className="empty-state">{filtered ? noMatchText : emptyText}</p>
  }

  return (
    <>
      <div className="table-wrap-new">
        <table className={['models-table', 'config-rows-table', tableClassName].filter(Boolean).join(' ')}>
          <thead>
            <tr>
              {columns.map((column) => (
                <th
                  key={column.key}
                  className={column.className}
                  style={column.align === 'right' ? { textAlign: 'right' } : undefined}
                >
                  {column.label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {visibleRows.map((row) => (
              <tr key={row.key} className={row.selected ? 'is-default' : undefined}>
                {row.cells.map((cell, index) => (
                  <td key={columns[index]?.key ?? index} className={columns[index]?.className}>
                    {cell}
                  </td>
                ))}
                {row.actions ? (
                  <td style={{ textAlign: 'right' }}>
                    <div className="row-actions">{row.actions}</div>
                  </td>
                ) : null}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <Pager {...pager} />
    </>
  )
}

export function TypeBadge({
  tone = 'kind',
  children,
}: {
  tone?: 'llm' | 'embedding' | 'rerank' | 'kind'
  children: ReactNode
}) {
  return <span className={`type-badge ${tone === 'kind' ? 'kind' : `type-${tone}`}`}>{children}</span>
}

export function DefaultBadge() {
  return <span className="default-badge">默认</span>
}

/** 默认列：已默认显示标记，未默认提供一个按钮入口，不再占用操作列。 */
export function DefaultCell({
  selected,
  locked = false,
  onSetDefault,
}: {
  selected: boolean
  locked?: boolean
  onSetDefault?: () => void
}) {
  if (selected) return <DefaultBadge />
  if (!onSetDefault) return null
  return (
    <Button variant="default" size="sm" disabled={locked} onClick={onSetDefault}>
      设为默认
    </Button>
  )
}
