import { CopyButton } from './CopyButton.tsx'
import { formatStamp } from '../format.ts'
import { Button } from './ui/Button.tsx'
import { Modal } from './ui/Modal.tsx'

export type VersionMark = '当前' | '已替换' | '已清空'

/** 历史版本详情弹窗：完整正文、状态、时间、id，以及恢复入口。 */
export function VersionDialog({
  title,
  mark,
  text,
  id,
  createdAt,
  updatedAt,
  canRestore,
  busy = false,
  onRestore,
  onClose,
}: {
  title: string
  mark: VersionMark
  text: string
  id: string
  createdAt?: string | null
  updatedAt?: string | null
  canRestore: boolean
  busy?: boolean
  onRestore: () => void
  onClose: () => void
}) {
  const tone = mark === '当前' ? 'good' : mark === '已清空' ? 'bad' : ''

  return (
    <Modal
      title={title}
      wide
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>关闭</Button>
          {text ? <CopyButton text={text} label="复制正文" /> : null}
          {canRestore ? (
            <Button variant="primary" disabled={busy} onClick={onRestore}>
              恢复这一版
            </Button>
          ) : null}
        </>
      }
    >
      <div className="dialog-meta">
        <span className={`tag ${tone}`}>{mark}</span>
        <span>
          创建 <b>{formatStamp(createdAt)}</b>
        </span>
        <span>
          更新 <b>{formatStamp(updatedAt)}</b>
        </span>
      </div>
      <div className="dialog-body">
        <p className="pre">{text || '—'}</p>
      </div>
      <p className="dialog-id">
        id <span className="mono">{id}</span>
      </p>
    </Modal>
  )
}
