import { Tabs } from '../components/ui/Tabs.tsx'
import { readEnum, useRoute } from '../route.tsx'
import { DocIngestsPage } from './DocIngestsPage.tsx'
import { KindConfigPage } from './KindConfigPage.tsx'

const TABS = [
  { value: 'config', label: '解析配置' },
  { value: 'runs', label: '解析记录' },
] as const

const VALUES = TABS.map((tab) => tab.value)

/** 配置和它的运行记录是同一件事，放在一页的两个标签里。 */
export function ParserPage() {
  const { params, setQuery } = useRoute()
  const tab = readEnum(params, 'tab', VALUES, 'config')

  return (
    <>
      <div className="page page-tabs wide">
        <Tabs
          items={TABS}
          value={tab}
          ariaLabel="文档解析"
          onChange={(next) => setQuery({ tab: next === 'config' ? null : next })}
        />
      </div>
      {tab === 'config' ? (
        <KindConfigPage
          kindId="parser"
          title="文档解析"
          lede="文件改过才会重新解析；也可以点「立即解析」手动跑一次。"
          allowMultiple
          hideDefault
          trackRuns
          showFields={['strategy', 'doc_dir', 'suffixes', 'run_mode', 'run_at']}
        />
      ) : null}
      {tab === 'runs' ? <DocIngestsPage /> : null}
    </>
  )
}
