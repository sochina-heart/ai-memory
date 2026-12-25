import { useState } from 'react'
import { ApiError, errorText, postTool } from '../api.ts'
import { Banner, FlashBanner } from './Banner.tsx'
import { Button } from './ui/Button.tsx'
import { Card } from './ui/Card.tsx'
import { useSession } from '../session.tsx'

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

/** 审核页的「技能草稿」标签，不再单独占一个页面。 */
export function SkillDraftsPanel() {
  const { token } = useSession()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [ids, setIds] = useState<string[] | null>(null)

  async function generate() {
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const payload = await postTool('memory_skill_drafts', {}, token)
      const next = idsOf(payload.ids)
      setIds(next)
      const count = typeof payload.count === 'number' && Number.isFinite(payload.count) ? payload.count : next.length
      setNotice(count === 0 ? '这次没有写出新草稿。' : `写出 ${count} 份草稿。`)
    } catch (reason) {
      setIds(null)
      setError(draftError(reason))
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      <section className="maint maint-compact">
        <Card title="从稳定流程生成草稿">
          <p className="muted-hint">
            扫描流程类记忆。失败次数为 0、成功次数达到门槛（默认 3）的才会写出草稿。像密钥的正文会跳过。也可在「定时任务 → 技能草稿」按间隔自动生成，默认关闭。
          </p>
          <Button variant="primary" className="draft-generate" disabled={busy} onClick={() => void generate()}>
            {busy ? '生成中' : '生成草稿'}
          </Button>
          {ids && ids.length > 0 ? (
            <ul className="config-list">
              {ids.map((id) => (
                <li key={id} className="mono">
                  {id}
                </li>
              ))}
            </ul>
          ) : null}
        </Card>
        <Card title="确认方式">
          <ul className="config-list">
            <li>草稿写在服务端 data/skill-drafts/，也可以用 AI_MEMORY_SKILL_DRAFT_DIR 换目录。</li>
            <li>文件开头是 confirmed: false，后面是来源编号和记忆正文。</li>
            <li>把 confirmed 改成 true 之后，同一条记忆不会再被覆盖，也不会出现在下一次的编号里。</li>
            <li>这一页只显示条数和来源编号，不读草稿正文。</li>
          </ul>
        </Card>
      </section>
    </>
  )
}