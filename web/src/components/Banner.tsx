import { useEffect, useRef, useState } from 'react'
import { CopyButton } from './CopyButton.tsx'
import { CloseButton } from './ui/CloseButton.tsx'

const FLASH_MS = 8000

export function Banner({
  tone = 'neutral',
  text,
  onClose,
}: {
  tone?: 'neutral' | 'bad'
  text: string
  onClose?: () => void
}) {
  const [gone, setGone] = useState(false)
  const onCloseRef = useRef(onClose)
  const timerRef = useRef<number | null>(null)
  onCloseRef.current = onClose

  useEffect(() => {
    setGone(false)
    timerRef.current = window.setTimeout(() => {
      timerRef.current = null
      setGone(true)
      onCloseRef.current?.()
    }, FLASH_MS)
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current)
        timerRef.current = null
      }
    }
  }, [text])

  if (gone) return null

  const close = () => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current)
      timerRef.current = null
    }
    setGone(true)
    onCloseRef.current?.()
  }

  return (
    <div className={tone === 'bad' ? 'banner bad' : 'banner'} role={tone === 'bad' ? 'alert' : 'status'}>
      <p>{text}</p>
      {tone === 'bad' ? <CopyButton text={text} label="复制错误" /> : null}
      <CloseButton onClick={close} label="关闭提示" />
    </div>
  )
}

/** 和 Banner 一样：可关闭，8 秒后自动消失。 */
export function FlashBanner(props: {
  tone?: 'neutral' | 'bad'
  text: string
  onClose: () => void
}) {
  return <Banner {...props} />
}
