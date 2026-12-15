import { Tabs } from '../components/ui/Tabs.tsx'
import { readEnum, useRoute } from '../route.tsx'
import { KindConfigPage } from './KindConfigPage.tsx'
import { ModelsPage } from './ModelsPage.tsx'
import { StoragePage } from './StoragePage.tsx'

const TABS = [
  { value: 'models', label: '模型服务' },
  { value: 'qdrant', label: '向量存储' },
  { value: 'graphiti', label: 'Graphiti' },
  { value: 'storage', label: '对象存储' },
  { value: 'cache', label: '缓存服务' },
  { value: 'queue', label: '消息队列' },
] as const

const VALUES = TABS.map((tab) => tab.value)

/** 模型和各种存储共用一个连接入口，按标签切换，不再各占一个侧栏项。 */
export function ServicesPage() {
  const { params, setQuery } = useRoute()
  const tab = readEnum(params, 'tab', VALUES, 'models')

  return (
    <>
      <div className="page page-tabs">
        <Tabs
          items={TABS}
          value={tab}
          ariaLabel="服务连接"
          onChange={(next) => setQuery({ tab: next === 'models' ? null : next })}
        />
      </div>
      {tab === 'models' ? <ModelsPage /> : null}
      {tab === 'qdrant' ? (
        <KindConfigPage kindId="qdrant" title="向量存储" allowMultiple />
      ) : null}
      {tab === 'graphiti' ? (
        <KindConfigPage
          kindId="graphiti"
          title="Graphiti"
          lede="实体边写在这个库。"
          allowMultiple
          showFields={['uri', 'user', 'database']}
        />
      ) : null}
      {tab === 'storage' ? <StoragePage /> : null}
      {tab === 'cache' ? (
        <KindConfigPage
          kindId="cache"
          title="缓存服务"
          extraKindIds={['redis', 'garnet']}
          merged
        />
      ) : null}
      {tab === 'queue' ? (
        <KindConfigPage
          kindId="queue"
          title="消息队列"
          extraKindIds={['nats']}
          merged
        />
      ) : null}
    </>
  )
}