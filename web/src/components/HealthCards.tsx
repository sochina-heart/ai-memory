import { formatStamp } from '../format.ts'
import type { HealthView } from '../types.ts'
import { Card } from './ui/Card.tsx'
import { Tag } from './ui/Tag.tsx'

function valueOf(value: string | number | boolean | null | undefined, yes = '是', no = '否'): string {
  if (typeof value === 'boolean') return value ? yes : no
  if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  if (typeof value === 'string' && value) return value
  return '—'
}

export function HealthCards({ health }: { health: HealthView }) {
  const qdrant = health.vector_store === 'qdrant' || Boolean(health.qdrant_host)
  const address =
    health.qdrant_host && health.qdrant_port
      ? `${health.qdrant_host}:${health.qdrant_port}`
      : health.qdrant_host
  return (
    <div className="health-grid">
      <Card title={qdrant ? 'Qdrant' : '向量库'}>
        <dl className="meta">
          <dt>可用</dt>
          <dd>
            {health.ok === true ? (
              <Tag tone="success">可用</Tag>
            ) : health.ok === false ? (
              <Tag tone="danger">不可用</Tag>
            ) : (
              '—'
            )}
          </dd>
          <dt>存储</dt>
          <dd>{valueOf(health.vector_store)}</dd>
          <dt>集合</dt>
          <dd>{valueOf(health.collection)}</dd>
          <dt>向量维度</dt>
          <dd>{valueOf(health.embed_dims)}</dd>
          <dt>嵌入模型</dt>
          <dd>{valueOf(health.embed_model)}</dd>
          {address ? (
            <>
              <dt>地址</dt>
              <dd>{address}</dd>
            </>
          ) : null}
        </dl>
      </Card>
      <Card title="混合索引">
        <p>
          {health.hybrid_enabled === true ? (
            <Tag tone="success">已启用</Tag>
          ) : health.hybrid_enabled === false ? (
            <Tag>未启用</Tag>
          ) : (
            '—'
          )}
        </p>
      </Card>
      <Card title="蒸馏队列">
        <p>{valueOf(health.distill_queue)}</p>
      </Card>
      <Card title="备份">
        <dl className="meta">
          <dt>目标</dt>
          <dd>{valueOf(health.backup)}</dd>
          <dt>每日时刻</dt>
          <dd>{health.backup_at ? formatStamp(health.backup_at) : '未设置'}</dd>
          <dt>上次成功</dt>
          <dd>{health.backup_last_ok ? formatStamp(health.backup_last_ok) : '尚未成功'}</dd>
        </dl>
      </Card>
    </div>
  )
}
