import { useId, useRef, useState, type FormEvent } from 'react'
import { createPortal } from 'react-dom'
import { useSession } from '../session.tsx'
import { Button } from './ui/Button.tsx'
import { Modal } from './ui/Modal.tsx'

/** 右上角登录入口：只收访问令牌，保存在当前浏览器会话。 */
export function LoginControl() {
  const { token, setToken } = useSession()
  const [open, setOpen] = useState(false)
  const [draft, setDraft] = useState(token)
  const inputRef = useRef<HTMLInputElement>(null)
  const formId = useId()
  const inputId = `${formId}-token`

  function openDialog() {
    setDraft(token)
    setOpen(true)
  }

  function closeDialog() {
    setOpen(false)
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setToken(draft.trim())
    setOpen(false)
  }

  function logout() {
    setToken('')
    setDraft('')
    setOpen(false)
  }

  return (
    <>
      <button
        type="button"
        className={token ? 'login-trigger signed-in' : 'login-trigger'}
        aria-haspopup="dialog"
        aria-label={token ? '修改访问令牌' : '登录'}
        onClick={openDialog}
      >
        {token ? <span className="login-dot" aria-hidden="true" /> : null}
        {token ? '已登录' : '登录'}
      </button>
      {open
        ? createPortal(
            <Modal
              title="登录"
              onClose={closeDialog}
              initialFocusRef={inputRef}
              footer={
                <>
                  {token ? (
                    <Button className="login-logout" onClick={logout}>
                      退出登录
                    </Button>
                  ) : null}
                  <Button onClick={closeDialog}>取消</Button>
                  <Button variant="primary" type="submit" form={formId}>
                    使用
                  </Button>
                </>
              }
            >
              <form id={formId} className="login-form stack" onSubmit={submit}>
                <label htmlFor={inputId}>访问令牌</label>
                <input
                  ref={inputRef}
                  id={inputId}
                  type="password"
                  autoComplete="current-password"
                  spellCheck={false}
                  placeholder="与 AI_MEMORY_ACCESS_TOKEN 相同"
                  value={draft}
                  onChange={(event) => setDraft(event.target.value)}
                />
                <p>令牌只保存在这次浏览器会话里。</p>
              </form>
            </Modal>,
            document.body,
          )
        : null}
    </>
  )
}
