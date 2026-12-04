import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 后端地址。改后端端口只需要改这一处：
// 前端所有请求都走相对路径 `/v1/...`，由这里的 proxy 转发，
// 所以浏览器侧永远不会出现跨域问题。
const BACKEND = 'http://127.0.0.1:8787'

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      '/v1': {
        target: BACKEND,
        changeOrigin: true,
        // 两件事都要做：
        // 1. SSE 不能被中间层攒完再发：显式关掉缓冲。
        // 2. 后端没起时，http-proxy 默认回一个**空 body 的 500**，
        //    前端分不清「后端 500」和「后端根本没起来」。这里给它带上
        //    可识别的错误码，前端据此显示「后端未连接」而不是一句无用的 500。
        configure: (proxy) => {
          proxy.on('proxyRes', (proxyRes) => {
            if (proxyRes.headers['content-type']?.includes('text/event-stream')) {
              proxyRes.headers['x-accel-buffering'] = 'no'
            }
          })
          proxy.on('error', (err, _req, res) => {
            const r = res as { statusCode?: number; writeHead?: Function; end?: Function }
            if (typeof r.writeHead === 'function' && typeof r.end === 'function') {
              r.writeHead(502, { 'Content-Type': 'application/json' })
              r.end(JSON.stringify({ error: `proxy_error: ${err.message}`, code: 'backend_unreachable' }))
            }
          })
        },
      },
    },
  },
  preview: {
    port: 4173,
    proxy: {
      '/v1': { target: BACKEND, changeOrigin: true },
    },
  },
})
