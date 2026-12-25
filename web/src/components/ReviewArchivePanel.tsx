import { useCallback, useEffect, useRef, useState } from 'react'
import { errorText, forgetReview, isAbort, loadReviewArchive, restoreReview } from '../api.ts'
import { Banner, FlashBanner } from './Banner.tsx'
import { ConfirmDialog } from './ConfirmDialog.tsx'
import { Pager } from './Pager.tsx'
import { Button } from './ui/Button.tsx'
import { ClearableInput } from './ui/ClearableInput.tsx'
import { Select } from './ui/Select.tsx'
import { REVIEW_TOOLS } from '../review.ts'
import { ReviewSource } from './ReviewSource.tsx'
import { PAGE_SIZE_DEFAULT } from '../constants.ts'
import { formatStamp } from '../format.ts'
import { useSession } from '../session.tsx'
import type { ReviewArchiveRecord, ReviewTool } from '../types.ts'

type Filters = {
  tool: '' | ReviewTool
  project: string
  userId: string
}

const EMPTY: Filters = { tool: '', project: '', userId: '' }

export function ReviewArchivePanel() {
  const { token } = useSession()
  const [records, setRecords] = useState<ReviewArchiveRecord[] | null>(null)
  const [pagination, setPagination] = useState({
    page: 1,
    total_pages: 1,
    total: 0,
    page_size: PAGE_SIZE_DEFAULT,
    has_prev: false,
    has_next: false,
  })
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(PAGE_SIZE_DEFAULT)
  const [reloadKey, setReloadKey] = useState(0)
  const [filters, setFilters] = useState<Filters>(EMPTY)
  const [draft, setDraft] = useState<Filters>(EMPTY)
  const skipDraftEffect = useRef(true)
  const [busyId, setBusyId] = useState<number | null>(null)
  const [forgetTarget, setForgetTarget] = useState<ReviewArchiveRecord | null>(null)

  function updateDraft(patch: Partial<Filters>) {
    setDraft((current) => ({ ...current, ...patch }))
  }

  const commitFilters = useCallback(() => {
    setFilters(draft)
    setPage(1)
    setNotice(null)
  }, [draft])

  useEffect(() => {
    if (skipDraftEffect.current) {
      skipDraftEffect.current = false
      return
    }
    const timer = window.setTimeout(commitFilters, 300)
    return () => window.clearTimeout(timer)
  }, [commitFilters])

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadReviewArchive(page, pageSize, filters, token, controller.signal)
      .then((next) => {
        setRecords(next.records)
        setPagination(next.pagination)
        setError(null)
      })
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setError(errorText(reason))
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [token, page, pageSize, filters, reloadKey])

  async function restore(record: ReviewArchiveRecord) {
    setBusyId(record.id)
    setError(null)
    try {
      await restoreReview(record.id, token)
      setNotice(`已恢复 ${record.memory_id}，它回到待审队列，过期时间重新计算。`)
      setReloadKey((value) => value + 1)
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusyId(null)
    }
  }

  async function forget(record: ReviewArchiveRecord) {
    setBusyId(record.id)
    setError(null)
    try {
      await forgetReview(record.id, token)
      setNotice(`已删除归档记录 ${record.memory_id}。记忆本身没有动。`)
      setForgetTarget(null)
      setReloadKey((value) => value + 1)
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusyId(null)
    }
  }

  const filtered = filters.tool !== '' || filters.project !== '' || filters.userId !== ''

  return (
    <section className="config-block">
      <p className="help">超过审核过期小时的记录会移到这里；恢复后重新进入待审队列。</p>
      <div className="fields review-filters" role="group" aria-label="归档筛选">
        <label>
          来源
          <Select
            value={draft.tool}
            ariaLabel="来源"
            onChange={(next) => updateDraft({ tool: next as Filters['tool'] })}
            options={[{ value: '', label: '全部来源' }, ...REVIEW_TOOLS]}
          />
        </label>
        <label className="grow">
          项目
          <ClearableInput
            value={draft.project}
            maxLength={256}
            placeholder="完整项目名"
            onChange={(value) => updateDraft({ project: value })}
            onClear={() => updateDraft({ project: '' })}
            clearLabel="清除项目筛选"
          />
        </label>
        <label>
          用户
          <ClearableInput
            value={draft.userId}
            maxLength={256}
            placeholder="完整用户 id"
            onChange={(value) => updateDraft({ userId: value })}
            onClear={() => updateDraft({ userId: '' })}
            clearLabel="清除用户筛选"
          />
        </label>
        <div className="review-filter-actions">
          <Button
            variant="primary"
            className="refresh"
            disabled={loading}
            onClick={() => setReloadKey((value) => value + 1)}
          >
            {loading ? '读取中' : '刷新'}
          </Button>
          <Button
            onClick={() => {
              setDraft(EMPTY)
              setFilters(EMPTY)
              setPage(1)
              setNotice(null)
            }}
          >
            重置
          </Button>
        </div>
      </div>
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <div className="table-wrap-new">
        <table className="models-table review-archive-table">
          <thead>
            <tr>
              <th>归档时间</th>
              <th>来源</th>
              <th>项目</th>
              <th>用户</th>
              <th>记忆 id</th>
              <th>原因</th>
              <th style={{ textAlign: 'right' }}>操作</th>
            </tr>
          </thead>
          <tbody>
            {!records || records.length === 0 ? (
              <tr>
                <td colSpan={7} className="empty">
                  {loading
                    ? '正在读取…'
                    : error
                      ? '读取失败。'
                      : filtered
                        ? '没有匹配的归档记录。'
                        : '还没有归档记录。'}
                </td>
              </tr>
            ) : (
              records.map((record) => {
                const locked = busyId === record.id
                return (
                  <tr key={record.id}>
                    <td>{formatStamp(record.archived_at)}</td>
                    <td className="source-cell">
                      <ReviewSource tool={record.tool} entersSearch={record.enters_search} />
                    </td>
                    <td>{record.project || '—'}</td>
                    <td className="mono scope">{record.user_id || '—'}</td>
                    <td className="mono scope">
                      <div className="clip" title={record.memory_id}>
                        {record.memory_id}
                      </div>
                    </td>
                    <td>{record.reason === 'expired' ? '过期自动归档' : record.reason || '—'}</td>
                    <td style={{ textAlign: 'right' }}>
                      <div className="row-actions">
                        <Button
                          size="sm"
                          variant="danger"
                          disabled={locked}
                          onClick={() => setForgetTarget(record)}
                        >
                          删除
                        </Button>
                        <Button size="sm" disabled={locked} onClick={() => void restore(record)}>
                          恢复
                        </Button>
                      </div>
                    </td>
                  </tr>
                )
              })
            )}
          </tbody>
        </table>
      </div>
      <Pager
        page={pagination.page}
        pages={pagination.total_pages}
        total={pagination.total}
        pageSize={pagination.page_size}
        hasPrev={pagination.has_prev}
        hasNext={pagination.has_next}
        loading={loading}
        onPrev={() => setPage(Math.max(1, pagination.page - 1))}
        onNext={() => setPage(pagination.page + 1)}
        onPage={setPage}
        onPageSize={(size) => {
          setPageSize(size)
          setPage(1)
        }}
      />
      {forgetTarget ? (
        <ConfirmDialog
          title="删除这条归档记录"
          body={`只删除归档记录，记忆 ${forgetTarget.memory_id} 不会从库里消失。`}
          confirmLabel="删除归档"
          danger
          busy={busyId === forgetTarget.id}
          onConfirm={() => void forget(forgetTarget)}
          onCancel={() => setForgetTarget(null)}
        />
      ) : null}
    </section>
  )
}