import { cpSync, existsSync, readFileSync, statSync } from 'node:fs'
import { extname, resolve, sep } from 'node:path'
import { fileURLToPath } from 'node:url'
import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv, type Plugin } from 'vite'

const THEMES_DIR = fileURLToPath(new URL('./themes', import.meta.url))

/** 开发时直接提供 web/themes；普通构建把主题文件复制到 dist/themes。 */
function themesPlugin(): Plugin {
  return {
    name: 'ai-memory-themes',
    configureServer(server) {
      server.middlewares.use('/themes', (req, res) => {
        let rel = decodeURIComponent((req.url || '/').split('?')[0] || '/').replace(/^\/+/, '')
        if (rel.startsWith('themes/')) rel = rel.slice('themes/'.length)
        const file = rel && !rel.includes('..') ? resolve(THEMES_DIR, rel) : ''
        if (!file || !file.startsWith(THEMES_DIR + sep) || !existsSync(file) || !statSync(file).isFile()) {
          res.statusCode = 404
          res.setHeader('Content-Type', 'text/plain; charset=utf-8')
          res.end('not found')
          return
        }
        const ext = extname(file).toLowerCase()
        const type =
          ext === '.css'
            ? 'text/css; charset=utf-8'
            : ext === '.json'
              ? 'application/json; charset=utf-8'
              : 'text/plain; charset=utf-8'
        res.statusCode = 200
        res.setHeader('Content-Type', type)
        res.setHeader('Cache-Control', 'no-cache')
        res.end(readFileSync(file))
      })
    },
    closeBundle() {
      if (process.env.VITE_DEPLOY_BUILD === '1') return
      cpSync(THEMES_DIR, resolve(process.cwd(), 'dist', 'themes'), { recursive: true })
    },
  }
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const target = env.VITE_API_PROXY || 'http://127.0.0.1:8765'
  return {
    plugins: [react(), themesPlugin()],
    build: {
      // 部署脚本在受限环境里复制 public/ 会被安全策略拦截，改由脚本手工复制。
      copyPublicDir: process.env.VITE_DEPLOY_BUILD !== '1',
    },
    server: {
      proxy: {
        '/activity': {
          target,
          changeOrigin: true,
          secure: false,
        },
        '/dashboard': {
          target,
          changeOrigin: true,
          secure: false,
        },
      },
    },
  }
})
