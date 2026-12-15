import { useState } from 'react'
import { errorText, testConfig } from '../api.ts'

export type TestState = {
  status: 'pending' | 'ok' | 'bad'
  text: string
}

// 每个列表/弹窗共用的测试连接状态, key 区分不同记录
export function useConnectionTest(token: string) {
  const [states, setStates] = useState<Record<string, TestState>>({})

  async function run(key: string, body: Record<string, unknown>) {
    setStates((prev) => ({ ...prev, [key]: { status: 'pending', text: '测试中…' } }))
    try {
      const result = await testConfig(body, token)
      setStates((prev) => ({
        ...prev,
        [key]: {
          status: result.ok ? 'ok' : 'bad',
          text: result.message || (result.ok ? '连接成功' : '连接失败'),
        },
      }))
    } catch (error) {
      setStates((prev) => ({ ...prev, [key]: { status: 'bad', text: errorText(error) } }))
    }
  }

  return { states, run }
}

export function TestStateText({ state }: { state?: TestState }) {
  if (!state) return null
  return (
    <span className={`test-state ${state.status}`} title={state.text}>
      {state.text}
    </span>
  )
}
