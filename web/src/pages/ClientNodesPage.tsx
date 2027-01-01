import { useEffect, useState } from 'react'
import { errorText, isAbort, loadClientNodes, type ClientNodeFilters } from '../api.ts'
import { Banner } from '../components/Banner.tsx'
import { Pager } from '../components/Pager.tsx'
import { Button } from '../components/ui/Button.tsx'
import { SearchInput } from '../components/ui/SearchInput.tsx'
import { Select } from '../components/ui/Select.tsx'
import { Tag, type TagTone } from '../components/ui/Tag.tsx'
import { PAGE_SIZE_DEFAULT } from '../constants.ts'
import { formatStamp } from '../format.ts'
import { useSession } from '../session.tsx'
import type { ClientNode, ClientNodesView } from '../types.ts'

const EMPTY_FILTERS: ClientNodeFilters = {
  node: '',
  outdated: 'all',
  expired: 'all',
}

function outdatedTag(node: ClientNode): { label: string; tone: TagTone } {
  if (node.outdated === null) return { label: '未知', tone: 'info' }
  if (node.outdated) return { label: '落后', tone: 'danger' }
  return { label: '最新', tone: 'success' }
}

export function ClientNodesPage() {
  const { token } = useSession()
  const [view, setView] = useState<ClientNodesView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(PAGE_SIZE_DEFAULT)
  const [filters, setFilters] = useState<ClientNodeFilters>(EMPTY_FILTERS)
  const [nodeDraft, setNodeDraft] = useState('')
  const [reloadKey, setReloadKey] = useState(0)

  useEffect(() => {
    const trimmed = nodeDraft.trim()
    if (trimmed === filters.node) return
    const timer = window.setTimeout(() => {
      setFilters((current) => ({ ...current, node: trimmed }))
      setPage(1)
    }, 300)
    return () => window.clearTimeout(timer)
  }, [nodeDraft, filters.node])

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadClientNodes(page, pageSize, filters, token, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return
        setView(next)
        setError(null)
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setView(null)
        setError(errorText(reason))
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [token, page, pageSize, filters, reloadKey])

  const nodes = view?.nodes ?? []
  const pagination = view?.pagination
  const filtered =
    filters.node.trim() !== '' || filters.outdated !== 'all' || filters.expired !== 'all'

  function changeFilter(patch: Partial<ClientNodeFilters>) {
    setFilters((current) => ({ ...current, ...patch }))
    setPage(1)
  }

  function resetFilters() {
    setNodeDraft('')
    setFilters(EMPTY_FILTERS)
    setPage(1)
  }

  return (
    <div className="page wide">
      <section className="config-block">
        <div className="history-filters" role="group" aria-label="节点筛选">
          <label className="history-filter history-filter-keyword">
            <span>机器 ID</span>
            <SearchInput
              value={nodeDraft}
              onChange={setNodeDraft}
              onClear={() => setNodeDraft('')}
              placeholder="按机器 ID 筛选"
              ariaLabel="机器 ID"
              maxLength={64}
            />
          </label>
          <label className="history-filter">
            <span>版本状态</span>
            <Select
              value={filters.outdated}
              ariaLabel="版本状态"
              onChange={(next) => changeFilter({ outdated: next as ClientNodeFilters['outdated'] })}
              options={[
                { value: 'all', label: '全部' },
                { value: 'yes', label: '仅落后' },
                { value: 'no', label: '仅最新' },
              ]}
            />
          </label>
          <label className="history-filter">
            <span>在线状态</span>
            <Select
              value={filters.expired}
              ariaLabel="在线状态"
              onChange={(next) => changeFilter({ expired: next as ClientNodeFilters['expired'] })}
              options={[
                { value: 'all', label: '全部' },
                { value: 'no', label: '仅在线' },
                { value: 'yes', label: '仅已过期' },
              ]}
            />
          </label>
          <div className="history-filter-actions">
            <Button
              variant="primary"
              className="refresh"
              disabled={loading}
              onClick={() => setReloadKey((value) => value + 1)}
            >
              {loading ? '读取中' : '刷新'}
            </Button>
            <Button onClick={resetFilters}>重置</Button>
          </div>
        </div>
        <p className="help">
          服务端当前可下发 CLI 版本：<strong>{view?.latest_version ?? '未知'}</strong>
          {' · '}超过 {view?.expire_days ?? 7} 天未上报标为已过期
        </p>
        {error ? <Banner tone="bad" text={error} /> : null}
        <div className="table-wrap-new">
          <table className="models-table client-nodes-table">
            <thead>
              <tr>
                <th>机器 ID</th>
                <th>CLI 版本</th>
                <th>可下发版本</th>
                <th>版本状态</th>
                <th>最近上报时间</th>
                <th>在线状态</th>
              </tr>
            </thead>
            <tbody>
              {nodes.length === 0 ? (
                <tr>
                  <td colSpan={6} className="empty">
                    {loading
                      ? '正在读取…'
                      : error
                        ? '读取失败。'
                        : filtered
                          ? '没有符合筛选的节点。'
                          : '还没有节点上报。需要客户端升级到支持上报的 CLI 并调用一次后才会出现。'}
                  </td>
                </tr>
              ) : (
                nodes.map((node) => {
                  const version = outdatedTag(node)
                  return (
                    <tr key={node.node_id}>
                      <td className="mono">{node.node_id}</td>
                      <td className="mono">{node.cli_version}</td>
                      <td className="mono">{node.latest_version ?? '未知'}</td>
                      <td>
                        <Tag tone={version.tone}>{version.label}</Tag>
                      </td>
                      <td>{formatStamp(node.last_seen_at)}</td>
                      <td>
                        <Tag tone={node.expired ? 'warning' : 'success'}>
                          {node.expired ? '已过期' : '在线'}
                        </Tag>
                      </td>
                    </tr>
                  )
                })
              )}
            </tbody>
          </table>
        </div>
        <Pager
          page={pagination?.page ?? page}
          pages={pagination?.total_pages ?? 1}
          total={pagination?.total ?? 0}
          pageSize={pagination?.page_size ?? pageSize}
          hasPrev={Boolean(pagination?.has_prev)}
          hasNext={Boolean(pagination?.has_next)}
          loading={loading}
          onPrev={() => setPage(Math.max(1, (pagination?.page ?? page) - 1))}
          onNext={() => setPage((pagination?.page ?? page) + 1)}
          onPage={setPage}
          onPageSize={(size) => {
            setPageSize(size)
            setPage(1)
          }}
        />
      </section>
    </div>
  )
}
