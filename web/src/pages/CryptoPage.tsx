import { useEffect, useState } from 'react'
import { saveCrypto } from '../api.ts'
import { Banner, FlashBanner } from '../components/Banner.tsx'
import { Button } from '../components/ui/Button.tsx'
import { Select } from '../components/ui/Select.tsx'
import { Tag } from '../components/ui/Tag.tsx'
import { useConfig } from '../use-config.ts'

export function CryptoPage() {
  const { token, view, error, setError, notice, setNotice, busy, run } = useConfig()
  const [suite, setSuite] = useState('')
  const [days, setDays] = useState('90')

  useEffect(() => {
    if (!view?.crypto) return
    setSuite(view.crypto.suite)
    setDays(String(view.crypto.rotate_days))
  }, [view])

  async function onCrypto(rotateNow: boolean) {
    const rotateDays = Number(days)
    if (!days.trim() || !Number.isInteger(rotateDays)) {
      setError('轮换天数要是 0 到 3650 的整数')
      return
    }
    const switched = Boolean(view?.crypto && suite !== view.crypto.suite)
    const text =
      rotateNow || switched
        ? '已换上新的包装密钥和盐。当前进程不用重启，下次启动用新密钥。'
        : '轮换间隔已保存。'
    await run(
      () => saveCrypto({ suite, rotate_days: rotateDays, rotate_now: rotateNow }, token),
      text,
    )
  }

  const crypto = view?.crypto
  const locked = !view?.key_ready || busy

  return (
    <div className="page">
      {error ? <Banner tone="bad" text={error} /> : null}
      {notice ? <FlashBanner text={notice} onClose={() => setNotice(null)} /> : null}
      {view && !view.key_ready ? (
        <Banner
          tone="bad"
          text="还没有解密密钥。部署时先运行 python -m app.migrate_secrets，它会生成 data/secrets.key 并把 .env 里的密钥迁入数据库。"
        />
      ) : null}
      {!view && !error ? <p className="empty">正在读取…</p> : null}

      {crypto ? (
        <section className="config-block">
          <h2>加密策略</h2>
          <div className="card">
            <form
              className="model-form-body model-form-body--two-col"
              onSubmit={(event) => {
                event.preventDefault()
                void onCrypto(false)
              }}
            >
              <label>
                策略
                <Select
                  value={suite}
                  ariaLabel="策略"
                  disabled={locked}
                  onChange={setSuite}
                  options={crypto.suites.map((item) => ({ value: item.id, label: item.label }))}
                />
              </label>
              <label>
                轮换天数
                <input
                  inputMode="numeric"
                  value={days}
                  disabled={locked}
                  onChange={(event) => setDays(event.target.value)}
                />
              </label>

              {crypto.key_in_environment ? (
                <p className="form-note span-2">
                  解密密钥来自环境变量 AI_MEMORY_SECRETS_KEY，定时轮换已停。去掉它、只留 data/secrets.key 才能轮换。
                </p>
              ) : null}

              <div className="crypto-meta span-2">
                <div>
                  <span>上次轮换</span>
                  <b>
                    {crypto.rotated_at
                      ? crypto.rotated_at.slice(0, 16).replace('T', ' ')
                      : '—'}
                  </b>
                </div>
                <div>
                  <span>下次轮换</span>
                  <b>
                    {crypto.next_rotate_at
                      ? crypto.next_rotate_at.slice(0, 16).replace('T', ' ')
                      : '不会自动轮换'}
                  </b>
                </div>
                {crypto.due ? (
                  <div>
                    <span>状态</span>
                    <Tag tone="warning">已到轮换时间</Tag>
                  </div>
                ) : null}
              </div>
            </form>

            <div className="form-actions">
              <Button
                disabled={locked || crypto.key_in_environment}
                onClick={() => void onCrypto(true)}
              >
                立即轮换
              </Button>
              <Button variant="primary" disabled={locked} onClick={() => void onCrypto(false)}>
                保存策略
              </Button>
            </div>
          </div>
        </section>
      ) : null}
    </div>
  )
}
