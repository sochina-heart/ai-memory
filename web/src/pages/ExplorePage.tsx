import { Tabs } from '../components/ui/Tabs.tsx'
import { readEnum, useRoute } from '../route.tsx'
import { GraphPage } from './GraphPage.tsx'
import { SearchPage } from './SearchPage.tsx'
import { TimelinePage } from './TimelinePage.tsx'

const TABS = [
  { value: 'search', label: '智能检索' },
  { value: 'graph', label: '知识图谱' },
  { value: 'timeline', label: '演化时间线' },
] as const

const VALUES = TABS.map((tab) => tab.value)

/** 检索和图谱都是找记忆，合并成一页的两个视图。 */
export function ExplorePage() {
  const { params, setQuery } = useRoute()
  const tab = readEnum(params, 'tab', VALUES, 'search')

  return (
    <>
      <div className="page page-tabs wide">
        <Tabs
          items={TABS}
          value={tab}
          ariaLabel="检索视图"
          onChange={(next) => setQuery({ tab: next === 'search' ? null : next })}
        />
      </div>
      {tab === 'search' ? <SearchPage /> : null}
      {tab === 'graph' ? <GraphPage /> : null}
      {tab === 'timeline' ? <TimelinePage /> : null}
    </>
  )
}
