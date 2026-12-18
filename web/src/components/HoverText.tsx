import { useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'

const TIP_WIDTH = 420
const GAP = 10
const EDGE = 12
const HIDE_DELAY = 140

type TipState = {
  left: number
  width: number
  top?: number
  bottom?: number
}

/** 文本被缩略时，鼠标移上去用浮层展示完整内容。 */
export function HoverText({
  text,
  className,
  as = 'span',
  children,
}: {
  text?: string | null
  className?: string
  as?: 'span' | 'div'
  children: ReactNode
}) {
  const anchor = useRef<HTMLDivElement | null>(null)
  const timer = useRef<number | null>(null)
  const [tip, setTip] = useState<TipState | null>(null)

  const cancel = () => {
    if (timer.current !== null) {
      window.clearTimeout(timer.current)
      timer.current = null
    }
  }

  const show = () => {
    cancel()
    const node = anchor.current
    const value = text?.trim()
    if (!node || !value) return
    // 字符没被截短、盒子也没溢出时，正文已经完整可见
    const clipped =
      node.scrollWidth - node.clientWidth > 1 || node.scrollHeight - node.clientHeight > 1
    if (!clipped && typeof children === 'string' && children.trim() === value) return
    const rect = node.getBoundingClientRect()
    const width = Math.min(TIP_WIDTH, window.innerWidth - EDGE * 2)
    const left = Math.max(EDGE, Math.min(rect.left, window.innerWidth - width - EDGE))
    const below = window.innerHeight - rect.bottom
    if (below < 200 && rect.top > below) {
      setTip({ left, width, bottom: window.innerHeight - rect.top + GAP })
    } else {
      setTip({ left, width, top: rect.bottom + GAP })
    }
  }

  // 留一点缓冲，方便把鼠标移进浮层里滚动长正文
  const hide = () => {
    cancel()
    timer.current = window.setTimeout(() => {
      timer.current = null
      setTip(null)
    }, HIDE_DELAY)
  }

  const Tag = as as 'div'

  return (
    <>
      <Tag ref={anchor} className={className} onMouseEnter={show} onMouseLeave={hide}>
        {children}
      </Tag>
      {tip && text
        ? createPortal(
            <div
              className="hover-tip"
              role="tooltip"
              style={{ left: tip.left, width: tip.width, top: tip.top, bottom: tip.bottom }}
              onMouseEnter={cancel}
              onMouseLeave={hide}
            >
              {text}
            </div>,
            document.body,
          )
        : null}
    </>
  )
}
