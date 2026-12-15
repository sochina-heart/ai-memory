import { Tabs } from '../components/ui/Tabs.tsx'
import { readEnum, useRoute } from '../route.tsx'
import { CorePage } from './CorePage.tsx'
import { MemoriesPage } from './MemoriesPage.tsx'
import { MemoryHealthPage } from './MemoryHealthPage.tsx'

const TABS = [
  { value: 'list', label: '记忆列表' },
  { value: 'core', label: '核心记忆' },
  { value: 'health', label: '记忆健康' },
] as const

const VALUES = TABS.map((tab) => tab.value)

/** 记忆列表、核心记忆和健康看板是同一份数据的三种视图。 */
export function MemoryPage() {
  const { params, setQuery } = useRoute()
  const tab = readEnum(params, 'tab', VALUES, 'list')

  return (
    <>
      <div className="page page-tabs wide">
        <Tabs
          items={TABS}
          value={tab}
          ariaLabel="记忆视图"
          onChange={(next) => setQuery({ tab: next === 'list' ? null : next })}
        />
      </div>
      {tab === 'list' ? <MemoriesPage /> : null}
      {tab === 'core' ? <CorePage /> : null}
      {tab === 'health' ? <MemoryHealthPage /> : null}
    </>
  )
}
