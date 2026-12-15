import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv } from 'vite'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const target = env.VITE_API_PROXY || 'http://127.0.0.1:8765'
  return {
    plugins: [react()],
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
