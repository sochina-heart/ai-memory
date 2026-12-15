import { CopyButton } from './CopyButton.tsx'
import { CloseButton } from './ui/CloseButton.tsx'

export function Banner({
  tone = 'neutral',
  text,
  onClose,
}: {
  tone?: 'neutral' | 'bad'
  text: string
  onClose?: () => void
}) {
  return (
    <div className={tone === 'bad' ? 'banner bad' : 'banner'} role={tone === 'bad' ? 'alert' : 'status'}>
      <p>{text}</p>
      {tone === 'bad' ? <CopyButton text={text} label="复制错误" /> : null}
      {onClose ? <CloseButton onClick={onClose} label="关闭提示" /> : null}
    </div>
  )
}
