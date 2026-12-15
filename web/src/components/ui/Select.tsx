import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from 'react'
import { createPortal } from 'react-dom'

export type SelectOption = {
  value: string
  label: ReactNode
  disabled?: boolean
}

type PanelLayout = {
  left: number
  top: number
  width: number
  maxHeight: number
}

/**
 * Element 风格下拉：白底细描边触发器 + 圆角浮层。
 * 原生 select 的下拉面板样式无法定制，所以自绘浮层，浮层挂到 body 上避免被弹窗/表格裁剪。
 */
export function Select({
  value,
  onChange,
  options,
  placeholder = '请选择',
  disabled = false,
  className = '',
  ariaLabel,
}: {
  value: string
  onChange: (value: string) => void
  options: readonly SelectOption[]
  placeholder?: string
  disabled?: boolean
  className?: string
  ariaLabel?: string
}) {
  const [open, setOpen] = useState(false)
  const [active, setActive] = useState(-1)
  const [layout, setLayout] = useState<PanelLayout | null>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const panelRef = useRef<HTMLDivElement>(null)

  const selectedIndex = options.findIndex((item) => item.value === value)
  const selected = selectedIndex >= 0 ? options[selectedIndex] : undefined

  // 按触发器位置计算浮层坐标，下方空间不足时向上展开。
  const place = useCallback(() => {
    const element = triggerRef.current
    if (!element) return
    const rect = element.getBoundingClientRect()
    const gap = 6
    const desired = Math.min(280, options.length * 34 + 8)
    const below = window.innerHeight - rect.bottom - 12
    const above = rect.top - 12
    const upward = below < Math.min(desired, 140) && above > below
    const width = Math.min(Math.max(rect.width, 140), window.innerWidth - rect.left - 10)

    if (upward) {
      const height = Math.max(80, Math.min(desired, above - gap))
      setLayout({ left: rect.left, top: rect.top - gap - height, width, maxHeight: height })
    } else {
      setLayout({
        left: rect.left,
        top: rect.bottom + gap,
        width,
        maxHeight: Math.max(80, Math.min(desired, below - gap)),
      })
    }
  }, [options.length])

  useLayoutEffect(() => {
    if (open) place()
  }, [open, place])

  // 打开时：点击外部关闭，滚动/缩放时跟随触发器重新定位。
  useEffect(() => {
    if (!open) return
    const onPointerDown = (event: MouseEvent) => {
      const target = event.target as Node
      if (triggerRef.current?.contains(target) || panelRef.current?.contains(target)) return
      setOpen(false)
    }
    const onScroll = () => place()
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onPointerDown)
    document.addEventListener('scroll', onScroll, true)
    window.addEventListener('resize', onScroll)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onPointerDown)
      document.removeEventListener('scroll', onScroll, true)
      window.removeEventListener('resize', onScroll)
      document.removeEventListener('keydown', onKey)
    }
  }, [open, place])

  useEffect(() => {
    if (!open || active < 0) return
    panelRef.current?.querySelector(`[data-index="${active}"]`)?.scrollIntoView({ block: 'nearest' })
  }, [open, active])

  function openPanel() {
    setActive(selectedIndex)
    setOpen(true)
  }

  function choose(index: number) {
    const item = options[index]
    if (!item || item.disabled) return
    onChange(item.value)
    setOpen(false)
  }

  function onTriggerKeyDown(event: KeyboardEvent<HTMLButtonElement>) {
    if (disabled) return
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault()
      if (!open) {
        setActive(selectedIndex >= 0 ? selectedIndex : 0)
        setOpen(true)
        return
      }
      const step = event.key === 'ArrowDown' ? 1 : -1
      let next = active
      for (let i = 0; i < options.length; i += 1) {
        next = (next + step + options.length) % options.length
        if (!options[next]?.disabled) {
          setActive(next)
          break
        }
      }
    } else if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault()
      if (!open) openPanel()
      else choose(active)
    } else if (event.key === 'Escape') {
      setOpen(false)
    }
  }

  const panel =
    open && layout
      ? createPortal(
          <div
            ref={panelRef}
            className="select-panel"
            role="listbox"
            aria-label={ariaLabel}
            style={{
              left: layout.left,
              top: layout.top,
              width: layout.width,
              maxHeight: layout.maxHeight,
            }}
          >
            {options.length === 0 ? <div className="select-empty">暂无选项</div> : null}
            {options.map((item, index) => (
              <div
                key={item.value}
                role="option"
                aria-selected={item.value === value}
                aria-disabled={item.disabled || undefined}
                data-index={index}
                data-active={index === active || undefined}
                data-disabled={item.disabled || undefined}
                className="select-option"
                onMouseEnter={() => {
                  if (!item.disabled) setActive(index)
                }}
                onClick={() => choose(index)}
              >
                <span className="select-option-label">{item.label}</span>
                {item.value === value ? (
                  <svg
                    className="select-option-check"
                    width="12"
                    height="12"
                    viewBox="0 0 12 12"
                    fill="none"
                    aria-hidden="true"
                  >
                    <path
                      d="m2.5 6.25 2.25 2.25L9.5 3.75"
                      stroke="currentColor"
                      strokeWidth="1.6"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  </svg>
                ) : null}
              </div>
            ))}
          </div>,
          document.body,
        )
      : null

  return (
    <div className={['select', className].filter(Boolean).join(' ')}>
      <button
        ref={triggerRef}
        type="button"
        className="select-trigger"
        role="combobox"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-label={ariaLabel}
        disabled={disabled}
        data-open={open || undefined}
        onClick={() => (open ? setOpen(false) : openPanel())}
        onKeyDown={onTriggerKeyDown}
      >
        <span className="select-value" data-placeholder={selected ? undefined : true}>
          {selected ? selected.label : placeholder}
        </span>
        <svg
          className="select-chevron"
          width="12"
          height="12"
          viewBox="0 0 12 12"
          fill="none"
          aria-hidden="true"
        >
          <path
            d="M2.75 4.5 6 7.75l3.25-3.25"
            stroke="currentColor"
            strokeWidth="1.6"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </button>
      {panel}
    </div>
  )
}
