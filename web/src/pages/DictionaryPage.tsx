import { useEffect, useState } from 'react'
import { errorText, isAbort, saveDictionaryItem } from '../api.ts'
import { Banner } from '../components/Banner.tsx'
import { Pager, useLocalPagination } from '../components/Pager.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Select } from '../components/ui/Select.tsx'
import { useDictionaries } from '../dictionaries.tsx'
import { useSession } from '../session.tsx'
import type { DictItem } from '../types.ts'

export function DictionaryPage() {
  const { token } = useSession()
  const { types, loading, error, reload } = useDictionaries()
  const [selected, setSelected] = useState('')

  const current = types.find((type) => type.code === selected) ?? types[0]
  const activeItems = (current?.items ?? []).filter((item) => item.active)
  const total = activeItems.length
  const { start, pageSize, pager } = useLocalPagination({ total, resetKey: current?.code ?? '' })
  const visibleItems = activeItems.slice(start, start + pageSize)

  return (
    <div className="page">
      <p className="form-note">码值由代码定义；这里只改显示名、排序和启用状态，新增项会在同步后自动出现。</p>
      <section className="toolbar">
        <label>
          字典
          <Select
            value={current?.code ?? ''}
            ariaLabel="字典"
            disabled={types.length === 0}
            onChange={setSelected}
            options={types.map((type) => ({
              value: type.code,
              label: `${type.name}（${type.code}）`,
            }))}
          />
        </label>
        <Button variant="primary" className="refresh" disabled={loading} onClick={reload}>
          {loading ? '读取中' : '刷新'}
        </Button>
      </section>
      {error ? <Banner tone="bad" text={error} /> : null}
      {loading && types.length === 0 ? <p className="empty">正在读取…</p> : null}
      {!loading && types.length === 0 && !error ? (
        <p className="empty">还没有字典数据。确认后端已经启动并完成代码同步。</p>
      ) : null}
      {current ? (
        <>
          <p className="form-note">{current.description || current.name}</p>
          <div className="table-wrap-new">
            <table className="models-table dictionary-table">
              <thead>
                <tr>
                  <th>码值</th>
                  <th>显示名</th>
                  <th>排序</th>
                  <th>启用</th>
                  <th style={{ textAlign: 'right' }}>操作</th>
                </tr>
              </thead>
              <tbody>
                {visibleItems.length === 0 ? (
                  <tr>
                    <td colSpan={5} className="empty">
                      这个字典还没有项。
                    </td>
                  </tr>
                ) : (
                  visibleItems.map((item) => (
                    <DictionaryRow
                      key={item.id}
                      typeCode={current.code}
                      item={item}
                      token={token}
                      onSaved={reload}
                    />
                  ))
                )}
              </tbody>
            </table>
          </div>
          <Pager {...pager} />
        </>
      ) : null}
    </div>
  )
}

function DictionaryRow({
  typeCode,
  item,
  token,
  onSaved,
}: {
  typeCode: string
  item: DictItem
  token: string
  onSaved: () => void
}) {
  const [label, setLabel] = useState(item.label)
  const [sort, setSort] = useState(String(item.sort_order))
  const [enabled, setEnabled] = useState(item.enabled)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    setLabel(item.label)
    setSort(String(item.sort_order))
    setEnabled(item.enabled)
    setError(null)
  }, [item])

  const dirty =
    label !== item.label || sort !== String(item.sort_order) || enabled !== item.enabled

  async function save() {
    const labelText = label.trim()
    if (!labelText) {
      setError('显示名要填写')
      return
    }
    const sortValue = Number(sort)
    if (!Number.isInteger(sortValue) || sortValue < 0) {
      setError('排序要是非负整数')
      return
    }
    setBusy(true)
    setError(null)
    try {
      await saveDictionaryItem(
        {
          type: typeCode,
          value: item.value,
          label: labelText,
          sort_order: sortValue,
          enabled,
        },
        token,
      )
      onSaved()
    } catch (reason) {
      if (!isAbort(reason)) setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  return (
    <tr>
      <td className="mono">{item.value}</td>
      <td>
        <input
          className="dict-label"
          value={label}
          disabled={busy}
          onChange={(event) => setLabel(event.target.value)}
        />
        {error ? <p className="form-note bad">{error}</p> : null}
      </td>
      <td>
        <input
          className="dict-sort"
          type="number"
          min={0}
          value={sort}
          disabled={busy}
          onChange={(event) => setSort(event.target.value)}
        />
      </td>
      <td>
        <label className="switch">
          <input
            type="checkbox"
            checked={enabled}
            disabled={busy}
            aria-label={`启用 ${item.value}`}
            onChange={(event) => setEnabled(event.target.checked)}
          />
          <span className="switch-track" aria-hidden="true">
            <span className="switch-thumb" />
          </span>
        </label>
      </td>
      <td style={{ textAlign: 'right' }}>
        <div className="row-actions">
          <Button size="sm" disabled={busy || !dirty} onClick={() => void save()}>
            {busy ? '保存中' : '保存'}
          </Button>
        </div>
      </td>
    </tr>
  )
}