import { useEffect, useState } from 'react'

export function useDraftParam(
  value: string,
  onCommit: (value: string) => void,
): [string, (value: string) => void, () => void] {
  const [draft, setDraft] = useState(value)
  const [tracked, setTracked] = useState(value)
  if (tracked !== value) {
    setTracked(value)
    setDraft(value)
  }

  useEffect(() => {
    if (draft === value) return
    const timer = window.setTimeout(() => onCommit(draft), 300)
    return () => window.clearTimeout(timer)
  }, [draft, value, onCommit])

  return [draft, setDraft, () => onCommit(draft)]
}
