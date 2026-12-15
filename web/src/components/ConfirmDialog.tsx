import { useRef } from 'react'
import { Button } from './ui/Button.tsx'
import { Modal } from './ui/Modal.tsx'

export function ConfirmDialog({
  title,
  body,
  confirmLabel,
  danger = false,
  busy = false,
  onConfirm,
  onCancel,
}: {
  title: string
  body: string
  confirmLabel: string
  danger?: boolean
  busy?: boolean
  onConfirm: () => void
  onCancel: () => void
}) {
  const cancelRef = useRef<HTMLButtonElement>(null)

  return (
    <Modal
      title={title}
      confirm
      onClose={onCancel}
      closeDisabled={busy}
      initialFocusRef={cancelRef}
      footer={
        <>
          <Button ref={cancelRef} onClick={onCancel} disabled={busy}>
            取消
          </Button>
          <Button variant={danger ? 'danger' : 'primary'} onClick={onConfirm} disabled={busy}>
            {busy ? '提交中' : confirmLabel}
          </Button>
        </>
      }
    >
      <p className="pre confirm-body">{body}</p>
    </Modal>
  )
}
