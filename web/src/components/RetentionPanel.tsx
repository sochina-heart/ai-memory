import { useEffect, useState } from 'react'
import {
  deleteRetentionRule,
  errorText,
  isAbort,
  loadRetention,
  runRetention,
  saveRetentionRule,
  saveRetentionSettings,
} from '../api.ts'
import { Banner, FlashBanner } from './Banner.tsx'
import { ConfirmDialog } from './ConfirmDialog.tsx'
import { Pager, useLocalPagination } from './Pager.tsx'
import { Button } from './ui/Button.tsx'
import { Select } from './ui/Select.tsx'
import { useSession } from '../session.tsx'
import type { RetentionCandidate, RetentionPass, RetentionRule, RetentionSettings } from '../types.ts'

const CATEGORIES = [
  { value: '', label: '全部类别' },
  { value: 'preference', label: '偏好' },
  { value: 'decision', label: '决定' },
  { value: 'gotcha', label: '易错点' },
  { value: 'command', label: '命令' },
  { value: 'fact', label: '事实' },
  { value: 'workflow', label: '流程' },
  { value: 'summary', label: '摘要' },
]

const REASONS: Record<string, string> = {
  ttl: '超过保留天数',
  orphan: '孤立事实',
  expired: '已经过期',
}

function reasonText(row: RetentionCandidate): string {
  return REASONS[row.reason] || row.reason
}

function actionText(row: RetentionCandidate): string {
  return row.action === 'invalidate' ? '将标记失效' : '只列出，留给自动清理'
}

/** TTL rules and a dry-run cleanup. Apply hides matches; it does not delete them. */
export function RetentionPanel() {
  const { token } = useSession()
  const [settings, setSettings] = useState<RetentionSettings | null>(null)
  const [rules, setRules] = useState<RetentionRule[]>([])
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [confirmApply, setConfirmApply] = useState(false)
  const [pass, setPass] = useState<RetentionPass | null>(null)
  const [draft, setDraft] = useState({ project: '', userId: '', category: '', ttl: '90' })
  const [reloadKey, setReloadKey] = useState(0)
  const candidates = pass?.candidates ?? []
  const { start, pageSize, pager } = useLocalPagination({
    total: candidates.length,
    resetKey: `${pass?.examined ?? 0}:${candidates.length}:${candidates[0]?.id ?? ''}`,
  })
  const visibleCandidates = candidates.slice(start, start + pageSize)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadRetention(token, controller.signal)
      .then((view) => {
        setSettings(view.settings)
        setRules(view.rules)
        setLoading(false)
      })
      .catch((reason) => {
        if (isAbort(reason)) return
        setError(errorText(reason))
        setLoading(false)
      })
    return () => controller.abort()
  }, [token, reloadKey])

  async function saveSettings() {
    if (!settings) return
    setBusy(true)
    setError(null)
    try {
      const saved = await saveRetentionSettings(
        {
          enabled: settings.enabled,
          interval_hours: Number(settings.interval_hours),
          orphan_days: Number(settings.orphan_days),
        },
        token,
      )
      setSettings(saved)
      setNotice('保留设置已保存。')
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  async function addRule() {
    const ttl = Number(draft.ttl)
    setBusy(true)
    setError(null)
    try {
      const saved = await saveRetentionRule(
        {
          project: draft.project.trim(),
          user_id: draft.userId.trim(),
          category: draft.category,
          ttl_days: ttl,
        },
        token,
      )
      setRules(saved.rules)
      setNotice('规则已保存。同一范围和类别再次保存会改天数。')
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  async function removeRule(id: number) {
    setBusy(true)
    setError(null)
    try {
      const saved = await deleteRetentionRule(id, token)
      setRules(saved.rules)
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  async function preview() {
    setBusy(true)
    setError(null)
    try {
      setPass(await runRetention('preview', token))
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  async function apply() {
    setBusy(true)
    setError(null)
    setConfirmApply(false)
    try {
      const result = await runRetention('apply', token)
      setPass(result)
      setNotice(
        result.truncated
          ? `这一轮标记了 ${result.invalidated ?? 0} 条。库还没看完，再执行一次会从停下的位置继续。`
          : `标记了 ${result.invalidated ?? 0} 条。`,
      )
      setReloadKey((value) => value + 1)
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="config-block">
      {error ? <Banner tone="bad" text={error} onClose={() => setError(null)} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <p className="help">
        规则按项目、用户和类别匹配，空白表示不限。更具体的规则优先。执行只写入失效时间，不物理删除。受保护的记忆和核心槽不会被选中。已经过期的只列出来，仍由自动清理删除。
      </p>
      {loading || !settings ? (
        <p className="empty">正在读取…</p>
      ) : (
        <>
          <div className="fields review-filters">
            <label>
              定时执行
              <Select
                value={settings.enabled ? '1' : '0'}
                ariaLabel="定时执行"
                onChange={(next) => setSettings({ ...settings, enabled: next === '1' })}
                options={[
                  { value: '0', label: '关闭' },
                  { value: '1', label: '开启' },
                ]}
              />
            </label>
            <label>
              间隔（小时）
              <input
                value={String(settings.interval_hours)}
                inputMode="numeric"
                onChange={(event) =>
                  setSettings({ ...settings, interval_hours: Number(event.target.value) || 0 })
                }
              />
            </label>
            <label>
              孤立事实天数
              <input
                value={String(settings.orphan_days)}
                inputMode="numeric"
                onChange={(event) =>
                  setSettings({ ...settings, orphan_days: Number(event.target.value) || 0 })
                }
              />
            </label>
            <Button onClick={() => void saveSettings()} disabled={busy}>
              保存设置
            </Button>
          </div>
          <p className="help">
            {settings.last_run ? `上次走完一轮：${settings.last_run}` : '还没有走完过一轮。'}
            孤立事实天数填 0 表示不清理没有出处的事实。
          </p>
          <div className="fields review-filters">
            <label className="grow">
              项目
              <input
                value={draft.project}
                placeholder="留空表示不限"
                maxLength={256}
                onChange={(event) => setDraft({ ...draft, project: event.target.value })}
              />
            </label>
            <label>
              用户
              <input
                value={draft.userId}
                placeholder="留空表示不限"
                maxLength={256}
                onChange={(event) => setDraft({ ...draft, userId: event.target.value })}
              />
            </label>
            <label>
              类别
              <Select
                value={draft.category}
                ariaLabel="类别"
                onChange={(next) => setDraft({ ...draft, category: next })}
                options={CATEGORIES}
              />
            </label>
            <label>
              保留天数
              <input
                value={draft.ttl}
                inputMode="numeric"
                onChange={(event) => setDraft({ ...draft, ttl: event.target.value })}
              />
            </label>
            <Button onClick={() => void addRule()} disabled={busy}>
              保存规则
            </Button>
          </div>
          {rules.length === 0 ? (
            <p className="empty">还没有规则。没有规则时，定时任务只会处理孤立事实。</p>
          ) : (
            <div className="table-wrap-new">
              <table className="models-table retention-policy-table">
                <thead>
                  <tr>
                    <th>项目</th>
                    <th>用户</th>
                    <th>类别</th>
                    <th>天数</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {rules.map((rule) => (
                    <tr key={rule.id}>
                      <td>{rule.project || '不限'}</td>
                      <td className="mono scope">{rule.user_id || '不限'}</td>
                      <td>{CATEGORIES.find((item) => item.value === rule.category)?.label || '不限'}</td>
                      <td>{rule.ttl_days}</td>
                      <td style={{ textAlign: 'right' }}>
                        <Button size="sm" variant="danger" disabled={busy} onClick={() => void removeRule(rule.id)}>
                          删除
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <div className="row-actions">
            <Button disabled={busy} onClick={() => void preview()}>
              预演
            </Button>
            <Button variant="danger" disabled={busy} onClick={() => setConfirmApply(true)}>
              执行这一轮
            </Button>
          </div>
          {pass ? (
            <>
              <p className="help">
                看了 {pass.examined ?? 0} 条。超过保留天数 {pass.counts?.ttl ?? 0}，孤立事实 {pass.counts?.orphan ?? 0}，已过期 {pass.counts?.expired ?? 0}。
                {pass.truncated ? ' 这一轮没有看完。' : ''}
                {pass.dry_run === false ? ` 已标记 ${pass.invalidated ?? 0} 条。` : ''}
              </p>
              {candidates.length === 0 ? (
                <p className="empty">这一轮没有命中。</p>
              ) : (
                <>
                  <div className="table-wrap-new">
                    <table className="models-table retention-preview-table">
                      <thead>
                        <tr>
                          <th>原因</th>
                          <th>正文</th>
                          <th>类别</th>
                          <th>天数</th>
                          <th>处理</th>
                        </tr>
                      </thead>
                      <tbody>
                        {visibleCandidates.map((row) => (
                          <tr key={`${row.reason}-${row.id}`}>
                            <td>{reasonText(row)}</td>
                            <td className="clip" title={row.excerpt}>{row.excerpt || '—'}</td>
                            <td>{row.category || '—'}</td>
                            <td>{row.age_days ?? '—'}</td>
                            <td>{actionText(row)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  <Pager {...pager} />
                </>
              )}
            </>
          ) : null}
        </>
      )}
      {confirmApply ? (
        <ConfirmDialog
          title="标记这一轮命中的记忆"
          body="会给超过保留天数和孤立事实写上失效时间。已经过期的不动。核心槽和受保护的记忆不会被选中。"
          confirmLabel="执行"
          danger
          busy={busy}
          onConfirm={() => void apply()}
          onCancel={() => setConfirmApply(false)}
        />
      ) : null}
    </section>
  )
}
