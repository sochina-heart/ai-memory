import { formatStamp, memoryTags, scopeText, truncateText } from '../format.ts'
import { HoverText } from './HoverText.tsx'
import { Button } from './ui/Button.tsx'
import { Tag } from './ui/Tag.tsx'
import type { MemoryItem } from '../types.ts'

export function MemoryTable({
  rows,
  empty,
  onOpen,
  anchorId,
}: {
  rows: MemoryItem[]
  empty: string
  onOpen: (id: string) => void
  anchorId?: string
}) {
  return (
    <div className="table-wrap" id={anchorId}>
      <table className="memories">
        <thead>
          <tr>
            <th>正文</th>
            <th>类别</th>
            <th>范围</th>
            <th>状态</th>
            <th>访问</th>
            <th>最近访问</th>
            <th>创建</th>
            <th>更新</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          {rows.length === 0 ? (
            <tr>
              <td colSpan={9} className="empty">
                {empty}
              </td>
            </tr>
          ) : (
            rows.map((row, index) => (
              <tr key={row.id || index} onClick={() => row.id && onOpen(row.id)}>
                <td>
                  <HoverText className="clip" text={row.memory}>
                    {row.memory ? truncateText(row.memory, 20) : '—'}
                  </HoverText>
                  {row.sources && row.sources.length > 0 ? (
                    <div className="help">{row.sources.join(' + ')}</div>
                  ) : null}
                </td>
                <td title={row.category || undefined}>
                  {row.category ? <Tag tone="primary">{row.category}</Tag> : '—'}
                </td>
                <td title={row.project || row.scope || undefined}>
                  {scopeText(row) === '—' ? (
                    '—'
                  ) : (
                    <Tag className="tag--truncate">{scopeText(row)}</Tag>
                  )}
                </td>
                <td>
                  <span className="tags">
                    {memoryTags(row).map((tag) => (
                      <span key={tag.key} className={`tag ${tag.tone}`}>
                        {tag.label}
                      </span>
                    ))}
                  </span>
                </td>
                <td className="time">{row.access_count ?? '—'}</td>
                <td className="time">{formatStamp(row.last_accessed_at)}</td>
                <td className="time">{formatStamp(row.created_at)}</td>
                <td className="time">{formatStamp(row.updated_at)}</td>
                <td className="act">
                  <Button
                    size="sm"
                    onClick={(event) => {
                      event.stopPropagation()
                      if (row.id) onOpen(row.id)
                    }}
                  >
                    查看
                  </Button>
                </td>
              </tr>
            ))
          )}
        </tbody>
      </table>
    </div>
  )
}
