import { Tabs } from '../components/ui/Tabs.tsx'
import { readEnum, useRoute } from '../route.tsx'
import { ConfigPage } from './ConfigPage.tsx'
import { CryptoPage } from './CryptoPage.tsx'
import { DictionaryPage } from './DictionaryPage.tsx'
import { EvalRecallPage } from './EvalRecallPage.tsx'
import { SchedulesPage } from './SchedulesPage.tsx'

const TABS = [
  { value: 'crypto', label: '加密设置' },
  { value: 'dicts', label: '字典管理' },
  { value: 'schedules', label: '定时任务' },
  { value: 'eval', label: '召回测评' },
  { value: 'app', label: '应用配置' },
] as const

const VALUES = TABS.map((tab) => tab.value)

/** 低频的系统级设置收进一页，侧栏只保留一个入口。 */
export function SystemSettingsPage() {
  const { params, setQuery } = useRoute()
  const tab = readEnum(params, 'tab', VALUES, 'crypto')

  return (
    <>
      <div className="page page-tabs">
        <Tabs
          items={TABS}
          value={tab}
          ariaLabel="系统设置"
          onChange={(next) => setQuery({ tab: next })}
        />
      </div>
      {tab === 'crypto' ? <CryptoPage /> : null}
      {tab === 'dicts' ? <DictionaryPage /> : null}
      {tab === 'schedules' ? <SchedulesPage /> : null}
      {tab === 'eval' ? <EvalRecallPage /> : null}
      {tab === 'app' ? <ConfigPage /> : null}
    </>
  )
}
