import { formatStamp, memoryTags, scopeText, truncateText } from '../format.ts'
import { HoverText } from './HoverText.tsx'
import { Button } from './ui/Button.tsx'
import { Tag } from './ui/Tag.tsx'
import type { MemoryItem } from '../types.ts'

function formatFactor(value: number | null | undefined): string | null {
  if (value === null || value === undefined || Number.isNaN(value)) return null
  const text = String(Math.round(value * 1_000_000) / 1_000_000)
  return text
}

function explainLine(row: MemoryItem): string | null {
  const box = row.explain
  if (!box) return null
  const parts = [
    `向量 ${formatFactor(box.dense) ?? '0'}`,
    `关键词 ${formatFactor(box.bm25) ?? '0'}`,
    `实体 ${formatFactor(box.graph) ?? '0'}`,
    box.rrf == null ? null : `融合 ${formatFactor(box.rrf)}`,
    box.access_factor == null ? null : `访问 ${formatFactor(box.access_factor)}`,
    box.quality_factor == null ? null : `质量 ${formatFactor(box.quality_factor)}`,
    box.cite_factor == null ? null : `引用 ${formatFactor(box.cite_factor)}`,
    box.score == null ? null : `得分 ${formatFactor(box.score)}`,
    row.reason ? `原因 ${row.reason}` : null,
  ]
  return parts.filter((part) => part).join(' · ')
}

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
            rows.map((row, index) => {
              const why = explainLine(row)
              return (
              <tr key={row.id || index} onClick={() => row.id && onOpen(row.id)}>
                <td>
                  <HoverText className="clip" text={row.memory}>
                    {row.memory ? truncateText(row.memory, 20) : '—'}
                  </HoverText>
                  {row.sources && row.sources.length > 0 ? (
                    <div className="help">{row.sources.join(' + ')}</div>
                  ) : null}
                  {why ? <div className="help explain-line">{why}</div> : null}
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
              )
            })
          )}
        </tbody>
      </table>
    </div>
  )
}
