import { useCallback, useEffect, useState } from 'react'
import { deleteOrphan, errorText, isAbort, loadEntities, mergeEntities, saveEntityAlias } from '../api.ts'
import { useSession } from '../session.tsx'
import type { EntityAdmin } from '../types.ts'
import { Banner } from './Banner.tsx'
import { Button } from './ui/Button.tsx'

export function EntityAdminPanel({
  sourceId,
  sourceName,
  onMerged,
}: {
  sourceId: string
  sourceName: string
  onMerged: () => void
}) {
  const { token } = useSession()
  const [data, setData] = useState<EntityAdmin | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [alias, setAlias] = useState('')
  const [canonical, setCanonical] = useState('')
  const [target, setTarget] = useState('')
  const [busy, setBusy] = useState(false)
  const [reloadKey, setReloadKey] = useState(0)

  const reload = useCallback(() => setReloadKey((value) => value + 1), [])

  useEffect(() => {
    const controller = new AbortController()
    loadEntities(token, controller.signal)
      .then((next) => {
        if (!controller.signal.aborted) {
          setData(next)
          setError(null)
        }
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setError(errorText(reason))
      })
    return () => controller.abort()
  }, [token, reloadKey])

  async function addAlias() {
    setBusy(true)
    try {
      await saveEntityAlias(alias, canonical, token)
      setAlias('')
      setCanonical('')
      reload()
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  async function merge() {
    if (!sourceId || !target.trim()) return
    setBusy(true)
    try {
      await mergeEntities(sourceId, target.trim(), token)
      setTarget('')
      reload()
      onMerged()
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  async function removeOrphan(uuid: string) {
    setBusy(true)
    try {
      await deleteOrphan(uuid, token)
      reload()
      onMerged()
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="card entity-admin">
      <h2>实体别名与合并</h2>
      <p className="help">别名只记名字。合并会把选中实体的关系挪到目标 uuid，然后删掉源实体，并记下被带走的事实。无主实体是没有关系、也没有被片段提及的节点。</p>
      {error ? <Banner tone="bad" text={error} /> : null}
      {data?.note ? <Banner text={data.note} /> : null}
      <div className="fields">
        <label>
          别名
          <input value={alias} onChange={(event) => setAlias(event.target.value)} />
        </label>
        <label>
          规范名
          <input value={canonical} onChange={(event) => setCanonical(event.target.value)} />
        </label>
        <Button disabled={busy || !alias.trim() || !canonical.trim()} onClick={() => void addAlias()}>
          保存别名
        </Button>
      </div>
      <div className="fields">
        <label className="grow">
          合并 {sourceName || '（先在图上点一个实体）'} →
          <input
            value={target}
            placeholder="目标实体 uuid"
            onChange={(event) => setTarget(event.target.value)}
          />
        </label>
        <Button variant="primary" disabled={busy || !sourceId || !target.trim()} onClick={() => void merge()}>
          合并
        </Button>
      </div>
      {data && data.aliases.length > 0 ? (
        <ul className="entity-list">
          {data.aliases.map((item) => (
            <li key={item.alias}>
              {item.alias} → {item.canonical}
            </li>
          ))}
        </ul>
      ) : (
        <p className="help">还没有别名。</p>
      )}
      <h3>无主实体</h3>
      {data && data.orphans.length > 0 ? (
        <ul className="entity-list">
          {data.orphans.map((item) => (
            <li key={item.uuid}>
              {item.name} <span className="mono">{item.uuid}</span>
              <Button size="sm" disabled={busy} onClick={() => void removeOrphan(item.uuid)}>
                删除
              </Button>
            </li>
          ))}
        </ul>
      ) : (
        <p className="help">没有无主实体。</p>
      )}
      {data && data.merges.length > 0 ? (
        <>
          <h3>最近合并</h3>
          <ul className="entity-list">
            {data.merges.map((item) => (
              <li key={item.id}>
                {item.source_name} → {item.target_name}
                {item.facts.length > 0 ? ` · ${item.facts.length} 条事实` : ''}
              </li>
            ))}
          </ul>
        </>
      ) : null}
    </section>
  )
}
