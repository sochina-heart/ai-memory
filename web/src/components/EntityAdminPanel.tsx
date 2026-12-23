import { useCallback, useEffect, useState } from 'react'
import {
  decideEntityAlign,
  deleteOrphan,
  errorText,
  isAbort,
  loadEntities,
  loadEntityAlign,
  mergeEntities,
  saveEntityAlias,
  startEntityAlign,
} from '../api.ts'
import type { EntityAlignSuggestion, EntityAlignView } from '../api.ts'
import type { EntityAdmin } from '../types.ts'
import { formatDateTime } from '../format.ts'
import { useSession } from '../session.tsx'
import { Banner } from './Banner.tsx'
import { ConfirmDialog } from './ConfirmDialog.tsx'
import { Button } from './ui/Button.tsx'
import { Tag, type TagTone } from './ui/Tag.tsx'

function alignDecisionTone(decision: string): TagTone {
  if (decision === 'accepted') return 'success'
  if (decision === 'revoked') return 'warning'
  return 'info'
}

function alignDecisionLabel(decision: string): string {
  if (decision === 'accepted') return '已采纳'
  if (decision === 'revoked') return '已撤回'
  return '已忽略'
}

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
  const [align, setAlign] = useState<EntityAlignView | null>(null)
  const [alignError, setAlignError] = useState<string | null>(null)
  const [alignNotice, setAlignNotice] = useState<string | null>(null)
  const [pending, setPending] = useState<{
    suggestion: EntityAlignSuggestion
    decision: 'accepted' | 'dismissed' | 'revoked'
  } | null>(null)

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
    loadEntityAlign(token, controller.signal)
      .then((next) => {
        if (!controller.signal.aborted) {
          setAlign(next)
          setAlignError(null)
        }
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setAlignError(errorText(reason))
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

  async function runAlign() {
    setBusy(true)
    try {
      const next = await startEntityAlign(token)
      setAlign(next)
      setAlignError(null)
      setAlignNotice(next.text ?? '实体对齐建议已开始')
    } catch (reason) {
      setAlignError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  async function submitDecision() {
    if (!pending) return
    setBusy(true)
    try {
      const next = await decideEntityAlign(
        pending.suggestion.suggestion_id,
        pending.decision,
        token,
        align?.selected_report || undefined,
      )
      setAlign(next)
      setAlignError(null)
      setAlignNotice(
        pending.decision === 'revoked'
          ? '已撤回对齐并恢复原别名。'
          : pending.decision === 'accepted'
            ? '已采纳，别名已写入别名表。'
            : '已记录忽略。',
      )
      setPending(null)
      if (pending.decision !== 'dismissed') reload()
    } catch (reason) {
      setAlignError(errorText(reason))
      setPending(null)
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
      <h3>AI 对齐建议</h3>
      <p className="help">
        先用名称相似度筛出候选对，再由对话模型判断是否同义 / 缩写 / 别名。只出建议；采纳只写别名表，不改图、不删实体，可撤回。
      </p>
      {alignError ? <Banner tone="bad" text={alignError} /> : null}
      {alignNotice ? <Banner text={alignNotice} /> : null}
      <div className="fields">
        <Button variant="primary" disabled={busy || Boolean(align?.running)} onClick={() => void runAlign()}>
          {align?.running ? '生成中…' : '生成对齐建议'}
        </Button>
      </div>
      {align && align.suggestions.length > 0 ? (
        <ul className="entity-list">
          {align.suggestions.map((item) => (
            <li key={item.suggestion_id}>
              {item.left_name} ↔ {item.right_name}
              {item.action === 'alias' ? (
                <Tag tone="info">
                  {item.alias_name} → {item.canonical_name}
                </Tag>
              ) : (
                <Tag tone="warning">需人工</Tag>
              )}
              {item.reason ? <span className="diag-sub"> {item.reason}</span> : null}
              {item.decision ? (
                <Tag tone={alignDecisionTone(item.decision.decision)}>
                  {alignDecisionLabel(item.decision.decision)}
                </Tag>
              ) : null}
              {item.decision?.decision === 'accepted' && item.decision.applied ? (
                <Button
                  size="sm"
                  disabled={busy}
                  onClick={() => setPending({ suggestion: item, decision: 'revoked' })}
                >
                  撤回
                </Button>
              ) : !item.decision || item.decision.decision === 'revoked' ? (
                <>
                  {item.action === 'alias' ? (
                    <Button
                      size="sm"
                      disabled={busy}
                      onClick={() => setPending({ suggestion: item, decision: 'accepted' })}
                    >
                      采纳
                    </Button>
                  ) : null}
                  <Button
                    size="sm"
                    disabled={busy}
                    onClick={() => setPending({ suggestion: item, decision: 'dismissed' })}
                  >
                    忽略
                  </Button>
                </>
              ) : null}
            </li>
          ))}
        </ul>
      ) : (
        <p className="help">还没有对齐建议。</p>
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
      {data && data.audits && data.audits.length > 0 ? (
        <>
          <h3>最近对齐操作</h3>
          <ul className="entity-list">
            {data.audits.slice(0, 10).map((item) => (
              <li key={item.id}>
                {item.action} · {item.alias} → {item.canonical} · {formatDateTime(item.created_at)}
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {pending ? (
        <ConfirmDialog
          title={
            pending.decision === 'revoked'
              ? '撤回已采纳的对齐'
              : pending.decision === 'accepted'
                ? '采纳这条对齐建议'
                : '忽略这条对齐建议'
          }
          body={
            pending.decision === 'revoked'
              ? '会把 ' + pending.suggestion.alias_name + ' 的别名恢复为采纳前的状态。'
              : pending.decision === 'accepted'
                ? '会写入别名：' +
                  pending.suggestion.alias_name +
                  ' → ' +
                  pending.suggestion.canonical_name +
                  '。不改图、不删实体。'
                : '只记录忽略，不修改别名表。'
          }
          confirmLabel={
            pending.decision === 'revoked'
              ? '撤回'
              : pending.decision === 'accepted'
                ? '采纳'
                : '忽略'
          }
          busy={busy}
          onConfirm={() => void submitDecision()}
          onCancel={() => setPending(null)}
        />
      ) : null}
    </section>
  )
}
