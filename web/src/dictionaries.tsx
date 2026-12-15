import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react'
import { errorText, isAbort, loadDictionaries } from './api.ts'
import { useSession } from './session.tsx'
import type { DictItem, DictType } from './types.ts'

type ItemsOptions = { activeOnly?: boolean; enabledOnly?: boolean }

type DictionaryValue = {
  types: DictType[]
  loading: boolean
  error: string | null
  reload: () => void
  label: (type: string, value: string, fallback?: string) => string
  items: (type: string, options?: ItemsOptions) => DictItem[]
}

const DictionaryContext = createContext<DictionaryValue | null>(null)

export function DictionaryProvider({ children }: { children: ReactNode }) {
  const { token } = useSession()
  const [types, setTypes] = useState<DictType[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [tick, setTick] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    loadDictionaries(token, controller.signal)
      .then((next) => {
        setTypes(next.types)
        setError(null)
      })
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setError(errorText(reason))
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [token, tick])

  const index = useMemo(() => {
    const map = new Map<string, Map<string, DictItem>>()
    for (const type of types) {
      map.set(type.code, new Map(type.items.map((item) => [item.value, item])))
    }
    return map
  }, [types])

  const reload = useCallback(() => setTick((value) => value + 1), [])

  const label = useCallback(
    (type: string, value: string, fallback?: string) => {
      return index.get(type)?.get(value)?.label ?? fallback ?? value
    },
    [index],
  )

  const items = useCallback(
    (type: string, options: ItemsOptions = {}) => {
      const { activeOnly = true, enabledOnly = true } = options
      const found = types.find((entry) => entry.code === type)
      if (!found) return []
      return found.items.filter(
        (item) => (!activeOnly || item.active) && (!enabledOnly || item.enabled),
      )
    },
    [types],
  )

  return (
    <DictionaryContext.Provider value={{ types, loading, error, reload, label, items }}>
      {children}
    </DictionaryContext.Provider>
  )
}

export function useDictionaries(): DictionaryValue {
  const value = useContext(DictionaryContext)
  if (!value) throw new Error('useDictionaries 需要 DictionaryProvider')
  return value
}
