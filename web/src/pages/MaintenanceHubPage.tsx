import { Tabs } from '../components/ui/Tabs.tsx'
import { readEnum, useRoute } from '../route.tsx'
import { RetentionPanel } from '../components/RetentionPanel.tsx'
import { MaintenancePage } from './MaintenancePage.tsx'
import { ProjectMaintenancePage } from './ProjectMaintenancePage.tsx'

const TABS = [
  { value: 'data', label: '备份与恢复' },
  { value: 'project', label: '项目维护' },
  { value: 'retention', label: '保留策略' },
] as const

const VALUES = TABS.map((tab) => tab.value)

/** 合并前的 tab=migrate / tab=delete 都落到「项目维护」。 */
function tabOf(params: URLSearchParams): (typeof VALUES)[number] {
  const raw = params.get('tab')
  if (raw === 'migrate' || raw === 'delete') return 'project'
  return readEnum(params, 'tab', VALUES, 'data')
}

/** 备份、迁移和删除都是不可逆的数据操作，收进同一页。 */
export function MaintenanceHubPage() {
  const { params, setQuery } = useRoute()
  const tab = tabOf(params)

  return (
    <>
      <div className="page page-tabs">
        <Tabs
          items={TABS}
          value={tab}
          ariaLabel="数据维护"
          onChange={(next) => setQuery({ tab: next === 'data' ? null : next })}
        />
      </div>
      {tab === 'data' ? <MaintenancePage /> : null}
      {tab === 'project' ? <ProjectMaintenancePage /> : null}
      {tab === 'retention' ? (
        <div className="page wide">
          <RetentionPanel />
        </div>
      ) : null}
    </>
  )
}
