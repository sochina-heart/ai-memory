import { useEffect, useState } from 'react'
import {
  ApiError,
  errorText,
  getMemory,
  isAbort,
  loadSkillDraft,
  loadSkillDrafts,
  postSkillDraft,
  postTool,
} from '../api.ts'
import { truncateText } from '../format.ts'
import { useSession } from '../session.tsx'
import { Banner, FlashBanner } from './Banner.tsx'
import { HoverText } from './HoverText.tsx'
import { Pager, useLocalPagination } from './Pager.tsx'
import { Button } from './ui/Button.tsx'
import { Card } from './ui/Card.tsx'
import { Modal } from './ui/Modal.tsx'
import { Tag } from './ui/Tag.tsx'
import type { SkillDraftDetail, SkillDraftRecord } from '../types.ts'

function idsOf(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  return value.filter((item): item is string => typeof item === 'string' && item.length > 0)
}

function draftError(reason: unknown): string {
  const payload = reason instanceof ApiError ? reason.payload : null
  const raw = typeof payload?.error === 'string' ? payload.error : errorText(reason)
  if (raw === 'internal error; see service logs') return '服务内部错误，详情在服务日志里。'
  return raw || errorText(reason)
}

function excerptOf(text: string): string {
  const first = text.split('\n').map((line) => line.trim()).find(Boolean) || ''
  return truncateText(first, 80)
}

function sourceIdsOf(row: SkillDraftRecord): string[] {
  if (Array.isArray(row.source_ids) && row.source_ids.length > 0) return row.source_ids
  return row.source_id ? [row.source_id] : []
}

function sourceLabel(row: SkillDraftRecord): string {
  const ids = sourceIdsOf(row)
  if (ids.length > 1) return `${ids.length} 条`
  return ids[0] ? truncateText(ids[0], 12) : '—'
}

async function rowsFromIds(ids: string[], token: string, signal: AbortSignal): Promise<SkillDraftRecord[]> {
  return Promise.all(
    ids.map(async (id) => {
      try {
        const detail = await getMemory(id, token, signal)
        const text = detail.memory?.memory || ''
        return {
          id,
          source_id: id,
          source_ids: [id],
          source_count: 1,
          confirmed: false,
          excerpt: excerptOf(text),
          updated_at: detail.memory?.updated_at || '',
        }
      } catch (reason) {
        if (isAbort(reason)) throw reason
        return {
          id,
          source_id: id,
          source_ids: [id],
          source_count: 1,
          confirmed: false,
          excerpt: '',
          updated_at: '',
        }
      }
    }),
  )
}

/** 审核页的「技能草稿」标签，不再单独占一个页面。 */
export function SkillDraftsPanel() {
  const { token } = useSession()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [records, setRecords] = useState<SkillDraftRecord[]>([])
  const [detail, setDetail] = useState<SkillDraftDetail | null>(null)
  const [detailError, setDetailError] = useState<string | null>(null)
  const [acting, setActing] = useState<string | null>(null)
  const { start, pageSize, pager } = useLocalPagination({ total: records.length })

  async function refresh(signal: AbortSignal) {
    const payload = await loadSkillDrafts(token, signal)
    setRecords(Array.isArray(payload.records) ? payload.records : [])
  }

  useEffect(() => {
    if (!token) {
      setRecords([])
      return
    }
    const controller = new AbortController()
    refresh(controller.signal).catch((reason: unknown) => {
      if (isAbort(reason) || controller.signal.aborted) return
      setRecords([])
      if (reason instanceof ApiError && reason.status === 404) return
      setError(draftError(reason))
    })
    return () => controller.abort()
  }, [token])

  async function generate() {
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const payload = await postTool('memory_skill_drafts', {}, token)
      const ids = idsOf(payload.ids)
      const count = typeof payload.count === 'number' && Number.isFinite(payload.count) ? payload.count : ids.length
      setNotice(count === 0 ? '这次没有写出新草稿。' : `写出 ${count} 份草稿。`)
      const controller = new AbortController()
      try {
        await refresh(controller.signal)
      } catch (reason) {
        if (!(reason instanceof ApiError) || reason.status !== 404) throw reason
        setRecords(await rowsFromIds(ids, token, controller.signal))
      }
    } catch (reason) {
      setError(draftError(reason))
    } finally {
      setBusy(false)
    }
  }

  async function act(row: SkillDraftRecord, action: 'confirm' | 'unconfirm' | 'publish') {
    setActing(row.id)
    setError(null)
    setNotice(null)
    try {
      const payload = await postSkillDraft(row.id, action, token)
      const labels = { confirm: '已确认', unconfirm: '已取消确认', publish: '已发布' }
      setNotice(`${labels[action]} ${row.id}`)
      if (detail?.id === row.id) setDetail(payload)
      const controller = new AbortController()
      await refresh(controller.signal)
    } catch (reason) {
      setError(draftError(reason))
    } finally {
      setActing(null)
    }
  }

  async function openDetail(row: SkillDraftRecord) {
    setDetailError(null)
    const controller = new AbortController()
    try {
      setDetail(await loadSkillDraft(row.id, token, controller.signal))
    } catch (reason) {
      if (!(reason instanceof ApiError) || reason.status !== 404) {
        setDetailError(draftError(reason))
        return
      }
      try {
        const memory = await getMemory(row.source_id || row.id, token, controller.signal)
        setDetail({
          ...row,
          text: memory.memory?.memory || row.excerpt,
        })
      } catch (fallback) {
        setDetailError(draftError(fallback))
      }
    }
  }

  const pageRows = records.slice(start, start + pageSize)

  return (
    <>
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <section className="maint maint-compact">
        <Card title="从稳定流程生成草稿">
          <Button variant="primary" className="draft-generate" disabled={busy} onClick={() => void generate()}>
            {busy ? '生成中' : '生成草稿'}
          </Button>
          <div className="table-wrap">
            <table className="memories">
              <thead>
                <tr>
                  <th>摘要</th>
                  <th>状态</th>
                  <th>来源</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {pageRows.length === 0 ? (
                  <tr>
                    <td colSpan={4} className="empty">
                      {token ? '还没有草稿。' : '登录后查看草稿。'}
                    </td>
                  </tr>
                ) : (
                  pageRows.map((row) => (
                    <tr key={row.id}>
                      <td>
                        <HoverText className="clip" text={row.excerpt}>
                          {row.excerpt ? truncateText(row.excerpt, 40) : '—'}
                        </HoverText>
                      </td>
                      <td>
                        <Tag tone={row.confirmed ? 'success' : 'warning'}>
                          {row.confirmed ? '已确认' : '未确认'}
                        </Tag>
                      </td>
                      <td>
                        <HoverText className="clip mono" text={sourceIdsOf(row).join('\n')}>
                          {sourceLabel(row)}
                        </HoverText>
                      </td>
                      <td>
                        <div className="row-actions">
                          <Button size="sm" onClick={() => void openDetail(row)}>
                            查看
                          </Button>
                          {row.confirmed ? (
                            <Button
                              size="sm"
                              disabled={acting === row.id}
                              onClick={() => void act(row, 'unconfirm')}
                            >
                              取消确认
                            </Button>
                          ) : (
                            <Button
                              size="sm"
                              disabled={acting === row.id}
                              onClick={() => void act(row, 'confirm')}
                            >
                              确认
                            </Button>
                          )}
                          {row.confirmed ? (
                            <Button
                              size="sm"
                              variant="primary"
                              disabled={acting === row.id}
                              onClick={() => void act(row, 'publish')}
                            >
                              发布
                            </Button>
                          ) : null}
                        </div>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
          {records.length > 0 ? <Pager {...pager} /> : null}
        </Card>
      </section>
      {detailError ? <Banner tone="bad" text={detailError} /> : null}
      {detail ? (
        <Modal
          title="草稿详情"
          wide
          onClose={() => setDetail(null)}
          footer={
            <>
              {detail.confirmed ? (
                <>
                  <Button
                    disabled={acting === detail.id}
                    onClick={() => void act(detail, 'unconfirm')}
                  >
                    取消确认
                  </Button>
                  <Button
                    variant="primary"
                    disabled={acting === detail.id}
                    onClick={() => void act(detail, 'publish')}
                  >
                    发布
                  </Button>
                </>
              ) : (
                <Button
                  variant="primary"
                  disabled={acting === detail.id}
                  onClick={() => void act(detail, 'confirm')}
                >
                  确认
                </Button>
              )}
              <Button onClick={() => setDetail(null)}>关闭</Button>
            </>
          }
        >
          <dl className="diag-detail">
            <div>
              <dt>状态</dt>
              <dd>{detail.confirmed ? '已确认' : '未确认'}</dd>
            </div>
            <div className="wide">
              <dt>来源</dt>
              <dd>
                {sourceIdsOf(detail).map((id) => (
                  <div key={id}>
                    <code>{id}</code>
                  </div>
                ))}
              </dd>
            </div>
          </dl>
          <pre className="memory-body">{detail.text || '—'}</pre>
        </Modal>
      ) : null}
    </>
  )
}
