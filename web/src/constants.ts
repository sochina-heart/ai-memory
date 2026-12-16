export const CATEGORIES = [
  'preference',
  'decision',
  'gotcha',
  'command',
  'fact',
  'workflow',
  'summary',
] as const

export const CORE_CATEGORIES = [
  'preference',
  'decision',
  'gotcha',
  'command',
  'fact',
  'workflow',
] as const

export const CATEGORY_LABELS: Record<(typeof CATEGORIES)[number], string> = {
  preference: 'preference 偏好',
  decision: 'decision 决策',
  gotcha: 'gotcha 坑',
  command: 'command 命令',
  fact: 'fact 事实',
  workflow: 'workflow 流程',
  summary: 'summary 总结',
}

export const MODES = ['hybrid', 'semantic', 'keyword'] as const

export const MODE_LABELS: Record<(typeof MODES)[number], string> = {
  hybrid: 'hybrid 混合',
  semantic: 'semantic 向量',
  keyword: 'keyword 关键词',
}

export const SLOTS = ['who', 'where', 'task'] as const

export type SlotName = (typeof SLOTS)[number]

export const SLOT_LABELS: Record<SlotName, string> = {
  who: 'who 身份',
  where: 'where 环境',
  task: 'task 任务',
}

export const NOTE_LABELS: Record<string, string> = {
  bm25_no_match: '关键词没有命中',
  category_no_match: '这个类别下没有命中',
  dense_unavailable: '向量检索不可用',
  dense_postfilter_expanded: '扩大向量候选后才有命中',
  no_relevant_match: '本页最高原始余弦低于弃答门槛，结果被清空',
  graph_unavailable: '图通道这次没读到',
}

export const TRIAL_KNOBS = [
  { key: 'rrf_k', label: 'RRF k', low: 1, high: 1000, integer: true },
  { key: 'rrf_w_dense', label: '向量权重', low: 0, high: 10, integer: false },
  { key: 'rrf_w_bm25', label: '关键词权重', low: 0, high: 10, integer: false },
  { key: 'rrf_w_entity', label: '实体权重', low: 0, high: 10, integer: false },
  { key: 'mmr_lambda', label: 'MMR λ', low: 0, high: 1, integer: false },
  { key: 'abstain_cosine_min', label: '弃答门槛', low: 0, high: 1, integer: false },
] as const

export type TrialKnobKey = (typeof TRIAL_KNOBS)[number]['key']

export const QUERY_MAX = 2000
export const TEXT_MAX = 4000
export const BODY_MAX = 65_536
// 包含范围下拉：三个 include_* 开关的预设组合，单选。
export const SCOPE_PRESETS = [
  { value: 'all', label: '全部（含 global）', global: true, cold: false, private: false, only: null },
  { value: 'project', label: '仅当前项目', global: false, cold: false, private: false, only: null },
  { value: 'cold', label: '冷藏', global: true, cold: true, private: false, only: 'cold' },
  { value: 'private', label: '私密', global: true, cold: false, private: true, only: 'private' },
  { value: 'everything', label: '全部包含', global: true, cold: true, private: true, only: null },
] as const

// 「只看冷藏 / 只看私密」：服务端没有这类过滤参数，只能按当前页数据筛。
export const SCOPE_ONLY = ['cold', 'private'] as const

// 记忆库状态筛选：服务端不提供状态参数，当前页前端过滤。
export const MEMORY_STATUSES = ['active', 'inactive'] as const
export const MEMORY_STATUS_LABELS: Record<(typeof MEMORY_STATUSES)[number] | 'all', string> = {
  all: '全部',
  active: '有效',
  inactive: '失效',
}

// 统一分页：所有列表页共用同一组每页条数与默认值。
export const PAGE_SIZES = [10, 20, 30, 40, 50] as const
export const PAGE_SIZE_DEFAULT = 10
