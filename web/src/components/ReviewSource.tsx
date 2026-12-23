import { reviewToolLabel } from '../review.ts'
import { Tag, type TagTone } from './ui/Tag.tsx'

const TONES: Record<string, TagTone> = {
  distill: 'primary',
  evolve: 'success',
  summary: 'warning',
  absorb: 'info',
  injection: 'danger',
  pii: 'warning',
  fact_audit: 'info',
  cross_scope: 'success',
}

/** 来源标签：不同来源用不同底色，日终总结另加「不进检索」。 */
export function ReviewSource({
  tool,
  entersSearch,
}: {
  tool: string
  entersSearch?: boolean
}) {
  return (
    <span className="review-source">
      <Tag tone={TONES[tool] ?? 'info'}>{reviewToolLabel(tool)}</Tag>
      {entersSearch === false ? <span className="source-note">不进检索</span> : null}
    </span>
  )
}