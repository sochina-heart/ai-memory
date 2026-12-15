import { useState } from 'react'
import { Button } from './ui/Button.tsx'

export function CopyButton({ text, label = '复制' }: { text: string; label?: string }) {
  const [done, setDone] = useState(false)

  async function copy() {
    try {
      if (navigator.clipboard) {
        await navigator.clipboard.writeText(text)
      } else {
        const area = document.createElement('textarea')
        area.value = text
        document.body.appendChild(area)
        area.select()
        document.execCommand('copy')
        area.remove()
      }
      setDone(true)
      window.setTimeout(() => setDone(false), 1500)
    } catch {
      setDone(false)
    }
  }

  return (
    <Button size="sm" onClick={() => void copy()}>
      {done ? '已复制' : label}
    </Button>
  )
}
