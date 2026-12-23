import type { ReviewTool } from './types.ts'

/** 审核记录的来源；筛选和列表共用同一份标签。 */
export const REVIEW_TOOLS: { value: ReviewTool; label: string }[] = [
  { value: 'distill', label: '蒸馏' },
  { value: 'evolve', label: '自动复查' },
  { value: 'summary', label: '日终总结' },
  { value: 'absorb', label: '吸收' },
  { value: 'injection', label: '注入标记' },
  { value: 'gap_cluster', label: '缺口聚类' },
  { value: 'pii', label: '隐私建议' },
  { value: 'fact_audit', label: '事实校验' },
  { value: 'cross_scope', label: '跨项目迁移' },
]

export function reviewToolLabel(value: string): string {
  return REVIEW_TOOLS.find((item) => item.value === value)?.label ?? (value || '—')
}
