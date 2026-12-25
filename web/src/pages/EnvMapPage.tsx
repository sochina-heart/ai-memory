import { useCallback, useEffect, useMemo, useState } from 'react'
import { errorText, isAbort, loadEnvMap, type EnvMapField, type EnvMapView } from '../api.ts'
import { Banner } from '../components/Banner.tsx'
import { Pager, useLocalPagination } from '../components/Pager.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Card } from '../components/ui/Card.tsx'
import { ClearableInput } from '../components/ui/ClearableInput.tsx'
import { Select } from '../components/ui/Select.tsx'
import { Tag, type TagTone } from '../components/ui/Tag.tsx'
import { useSession } from '../session.tsx'

const SOURCE_LABEL: Record<string, string> = {
  profile: '配置档案',
  env: '环境变量',
  default: '代码默认',
}

const SOURCE_TONE: Record<string, TagTone> = {
  profile: 'success',
  env: 'warning',
  default: 'info',
}

function valueText(field: EnvMapField): string {
  if (field.secret) return field.configured ? '已配置' : '未配置'
  if (field.value === null || field.value === undefined) return '—'
  if (typeof field.value === 'boolean') return field.value ? 'true' : 'false'
  return String(field.value)
}

function contains(haystack: string, needle: string): boolean {
  const text = needle.trim().toLowerCase()
  if (!text) return true
  return haystack.toLowerCase().includes(text)
}

export function EnvMapPage() {
  const { token } = useSession()
  const [view, setView] = useState<EnvMapView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reloadKey, setReloadKey] = useState(0)
  const [kindQuery, setKindQuery] = useState('')
  const [fieldQuery, setFieldQuery] = useState('')
  const [envQuery, setEnvQuery] = useState('')
  const [sourceQuery, setSourceQuery] = useState('')

  const refresh = useCallback(() => setReloadKey((value) => value + 1), [])

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadEnvMap(token, controller.signal)
      .then((next) => {
        if (controller.signal.aborted) return
        setView(next)
        setError(null)
        setLoading(false)
      })
      .catch((reason: unknown) => {
        if (isAbort(reason) || controller.signal.aborted) return
        setError(errorText(reason))
        setLoading(false)
      })
    return () => controller.abort()
  }, [token, reloadKey])

  const rows = useMemo(() => {
    if (!view) return []
    const found: { kindLabel: string; field: EnvMapField }[] = []
    for (const kind of view.kinds) {
      if (!contains(`${kind.kind} ${kind.label}`, kindQuery)) continue
      for (const field of kind.fields) {
        if (!contains(`${field.name} ${field.label} ${field.group ?? ''}`, fieldQuery)) continue
        if (!contains(field.env, envQuery)) continue
        if (sourceQuery && field.source !== sourceQuery) continue
        found.push({ kindLabel: kind.label, field })
      }
    }
    return found
  }, [view, kindQuery, fieldQuery, envQuery, sourceQuery])

  const { start, pageSize, pager } = useLocalPagination({
    total: rows.length,
    resetKey: `${kindQuery}\n${fieldQuery}\n${envQuery}\n${sourceQuery}`,
  })
  const visibleRows = rows.slice(start, start + pageSize)

  return (
    <div className="page">
      <div className="page-actions">
        <Button variant="primary" className="refresh" disabled={loading} onClick={refresh}>
          {loading ? '读取中' : '刷新'}
        </Button>
      </div>
      {error ? <Banner tone="bad" text={error} /> : null}
      {!view && !error ? <p className="empty">{loading ? '正在读取…' : '还没有配置数据。'}</p> : null}
      {view ? (
        <Card title="配置前缀对照">
          <p className="help">
            页面字段名与 <code>data/secrets.sqlite</code> 里保存的字段名都不带前缀；保存配置时按下面的环境变量名导出到进程环境。
            当前前缀 <code>{view.prefix}</code>，共 <strong>{view.count}</strong> 个环境变量绑定。
            密钥、密码和令牌字段只显示是否已配置，不返回值。
          </p>
          <p className="help">
            兼容别名：{view.alias_enabled ? (
              <code>{view.alias_prefixes.join(', ')}</code>
            ) : (
              '预留，尚未启用（ALIAS_PREFIXES 为空）'
            )}
            {' · '}密钥库：{view.key_ready ? '已就绪' : '未就绪'}
            {' · '}配置覆盖层：{view.overlay_enabled ? '开启' : '关闭'}
          </p>
          <div className="fields">
            <label>
              种类
              <ClearableInput
                value={kindQuery}
                placeholder="种类名或标识"
                onChange={setKindQuery}
                onClear={() => setKindQuery('')}
                clearLabel="清除种类筛选"
              />
            </label>
            <label className="grow">
              页面字段
              <ClearableInput
                value={fieldQuery}
                placeholder="字段名或说明"
                onChange={setFieldQuery}
                onClear={() => setFieldQuery('')}
                clearLabel="清除页面字段筛选"
              />
            </label>
            <label className="grow">
              环境变量
              <ClearableInput
                value={envQuery}
                placeholder="环境变量名"
                onChange={setEnvQuery}
                onClear={() => setEnvQuery('')}
                clearLabel="清除环境变量筛选"
              />
            </label>
            <label>
              当前来源
              <Select
                value={sourceQuery}
                ariaLabel="当前来源"
                onChange={setSourceQuery}
                options={[
                  { value: '', label: '全部' },
                  { value: 'profile', label: '配置档案' },
                  { value: 'env', label: '环境变量' },
                  { value: 'default', label: '代码默认' },
                ]}
              />
            </label>
            <span className="help">
              显示 {rows.length} 项
            </span>
          </div>
          <div className="table-wrap-new">
            <table className="models-table config-page-table">
              <thead>
                <tr>
                  <th>种类</th>
                  <th>页面字段</th>
                  <th>环境变量</th>
                  <th>当前来源</th>
                  <th>当前值</th>
                  <th>兼容别名</th>
                </tr>
              </thead>
              <tbody>
                {visibleRows.map(({ kindLabel, field }) => {
                  const text = valueText(field)
                  return (
                    <tr key={`${kindLabel}:${field.name}:${field.env}:${field.secret ? 's' : 'p'}`}>
                      <td>{kindLabel}</td>
                      <td>
                        {field.label}
                        <div className="mono">{field.name}{field.group ? ` · ${field.group}` : ''}</div>
                      </td>
                      <td>
                        {field.env ? <span className="mono">{field.env}</span> : <span className="help">—</span>}
                      </td>
                      <td>
                        <Tag tone={SOURCE_TONE[field.source] ?? 'info'}>
                          {SOURCE_LABEL[field.source] ?? field.source}
                        </Tag>
                      </td>
                      <td title={text}>
                        {text.length > 80 ? text.slice(0, 78) + '…' : text}
                      </td>
                      <td>
                        {field.aliases.length > 0 ? (
                          field.aliases.map((item) => (
                            <span key={item.env} className="mono">
                              {item.env}（{item.configured ? '已设置' : '未设置'}）
                            </span>
                          ))
                        ) : (
                          <span className="help">{field.env ? '预留，未启用' : '—'}</span>
                        )}
                      </td>
                    </tr>
                  )
                })}
                {rows.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="help">
                      没有匹配的配置项。
                    </td>
                  </tr>
                ) : null}
              </tbody>
            </table>
          </div>
          <Pager {...pager} />
        </Card>
      ) : null}
    </div>
  )
}
