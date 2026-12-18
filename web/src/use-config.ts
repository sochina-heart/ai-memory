import { useEffect, useState } from 'react'
import { errorText, isAbort, loadConfig, type ConfigView } from './api.ts'
import { useSession } from './session.tsx'

export function useConfig() {
  const { token } = useSession()
  const [view, setView] = useState<ConfigView | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    loadConfig(token, controller.signal)
      .then((next) => {
        setView(next)
        setError(null)
      })
      .catch((reason: unknown) => {
        if (!isAbort(reason)) setError(errorText(reason))
      })
    return () => controller.abort()
  }, [token])

  async function run(action: () => Promise<ConfigView>, text: string): Promise<boolean> {
    setBusy(true)
    try {
      const next = await action()
      setView(next)
      setNotice(next.parser_note || text)
      setError(null)
      return true
    } catch (reason) {
      if (!isAbort(reason)) setError(errorText(reason))
      return false
    } finally {
      setBusy(false)
    }
  }

  return { token, view, error, setError, notice, setNotice, busy, run }
}
