import type { ReactNode } from 'react'
import { TestStateText, type TestState } from '../ConnectionTest.tsx'
import { Button } from '../ui/Button.tsx'
import { Modal } from '../ui/Modal.tsx'

/** 表单字段外壳：标签 + 控件 + 可选说明，wide 时占满两列。 */
export function FormField({
  label,
  hint,
  wide = false,
  children,
}: {
  label: ReactNode
  hint?: ReactNode
  wide?: boolean
  children: ReactNode
}) {
  return (
    <label className={wide ? 'span-2' : undefined}>
      {label}
      {children}
      {hint ? <span className="muted-hint">{hint}</span> : null}
    </label>
  )
}

/** 表单里的开关行：标签在左、开关在右。 */
export function SwitchField({
  label,
  checked,
  disabled,
  onChange,
}: {
  label: ReactNode
  checked: boolean
  disabled?: boolean
  onChange: (checked: boolean) => void
}) {
  return (
    <div className="form-field-row">
      <span className="form-field-label">{label}</span>
      <label className="switch">
        <input
          type="checkbox"
          checked={checked}
          disabled={disabled}
          onChange={(event) => onChange(event.target.checked)}
        />
        <span className="switch-track" aria-hidden="true">
          <span className="switch-thumb" />
        </span>
      </label>
    </div>
  )
}

/** 配置弹窗外壳：标题、两列表单、测试连接、取消/保存。 */
export function ConfigFormModal({
  title,
  locked = false,
  submitting = false,
  wide = true,
  onClose,
  onSubmit,
  onTest,
  testState,
  saveLabel = '保存',
  children,
}: {
  title: ReactNode
  locked?: boolean
  submitting?: boolean
  wide?: boolean
  onClose: () => void
  onSubmit: () => void | Promise<void>
  onTest?: () => void
  testState?: TestState
  saveLabel?: string
  children: ReactNode
}) {
  const disabled = locked || submitting

  return (
    <Modal
      title={title}
      wide={wide}
      onClose={onClose}
      closeDisabled={submitting}
      footer={
        <>
          {onTest ? (
            <div className="foot-test">
              <Button variant="success" size="sm" disabled={disabled} onClick={onTest}>
                测试连接
              </Button>
              <TestStateText state={testState} />
            </div>
          ) : null}
          <Button onClick={onClose} disabled={submitting}>
            取消
          </Button>
          <Button
            variant="primary"
            type="submit"
            form="config-form"
            disabled={disabled}
          >
            {submitting ? '保存中…' : saveLabel}
          </Button>
        </>
      }
    >
      <form
        id="config-form"
        onSubmit={(event) => {
          event.preventDefault()
          void onSubmit()
        }}
      >
        <div className="model-form-body model-form-body--two-col">{children}</div>
      </form>
    </Modal>
  )
}
