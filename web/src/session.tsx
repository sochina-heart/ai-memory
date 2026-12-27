import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from 'react'
import { ApiError, errorText, isAbort, loadSummary, readToken, writeToken } from './api.ts'
import type { HealthView, Summary } from './types.ts'

type SessionValue = {
  token: string
  setToken: (value: string) => void
  health: HealthView | null
  activity: Summary['activity'] | null
  healthError: string | null
  loading: boolean
  refreshHealth: () => void
}

const SessionContext = createContext<SessionValue | null>(null)

export function SessionProvider({ children }: { children: ReactNode }) {
  const [token, setTokenState] = useState(readToken)
  const [health, setHealth] = useState<HealthView | null>(null)
  const [activity, setActivity] = useState<Summary['activity'] | null>(null)
  const [healthError, setHealthError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [tick, setTick] = useState(0)

  const setToken = useCallback((value: string) => {
    writeToken(value)
    setTokenState(value)
  }, [])

  const refreshHealth = useCallback(() => setTick((value) => value + 1), [])

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadSummary(null, token, controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return
        setHealth(data.health ?? null)
        setActivity(data.activity ?? null)
        setHealthError(data.ok === false ? data.error || data.health?.error || '健康检查没有通过。' : null)
        setLoading(false)
      })
      .catch((error: unknown) => {
        if (isAbort(error) || controller.signal.aborted) return
        setHealth(null)
        setActivity(null)
        if (error instanceof ApiError && error.status === 401 && token) {
          writeToken('')
          setTokenState('')
        }
        setHealthError(errorText(error))
        setLoading(false)
      })
    return () => controller.abort()
  }, [token, tick])

  return (
    <SessionContext.Provider
      value={{ token, setToken, health, activity, healthError, loading, refreshHealth }}
    >
      {children}
    </SessionContext.Provider>
  )
}

export function useSession(): SessionValue {
  const value = useContext(SessionContext)
  if (!value) throw new Error('useSession 需要 SessionProvider')
  return value
}
