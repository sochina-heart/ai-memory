import {
  useEffect,
  useId,
  useRef,
  type HTMLAttributes,
  type ReactNode,
  type RefObject,
} from 'react'
import { CloseButton } from './CloseButton.tsx'

/**
 * 全站弹窗外壳：统一标题、关闭按钮、底部操作区与 Esc 关闭。
 * 按项目约定，点击遮罩空白处不会关闭，避免误丢表单内容。
 * confirm 用于确认框：打开时焦点落在「取消」上，避免回车误触发危险操作。
 */
export function Modal({
  title,
  children,
  footer,
  wide = false,
  closeDisabled = false,
  initialFocusRef,
  confirm = false,
  onClose,
  ...rest
}: Omit<HTMLAttributes<HTMLElement>, 'title'> & {
  title: ReactNode
  children: ReactNode
  footer?: ReactNode
  wide?: boolean
  closeDisabled?: boolean
  initialFocusRef?: RefObject<HTMLElement | null>
  confirm?: boolean
  onClose: () => void
}) {
  const titleId = useId()
  const closeRef = useRef<HTMLButtonElement>(null)
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const target = initialFocusRef?.current ?? closeRef.current
    target?.focus()

    function onKey(event: KeyboardEvent) {
      if (event.key !== 'Escape') return
      event.preventDefault()
      event.stopImmediatePropagation()
      if (!closeDisabled) onCloseRef.current()
    }

    document.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('keydown', onKey, true)
      previous?.focus()
    }
  }, [closeDisabled, initialFocusRef])

  return (
    <div className="dialog-backdrop">
      <section
        {...rest}
        className={wide ? 'dialog wide' : 'dialog'}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        data-confirm={confirm ? 'true' : undefined}
      >
        <header className="model-form-head">
          <h2 id={titleId}>{title}</h2>
          <CloseButton ref={closeRef} onClick={onClose} disabled={closeDisabled} />
        </header>
        {children}
        {footer ? <footer className="model-form-foot">{footer}</footer> : null}
      </section>
    </div>
  )
}
